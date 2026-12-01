"""The AgentCollab hub: REST + WebSocket server, GitHub PR/CI pipeline, and the web UI."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import __version__, gitutil, metrics, permissions, skills
from . import sandbox as sandboxes
from .atlassian import Confluence, Jira
from .db import DatabaseUnavailable, is_postgres
from .github import GitHub, GitHubError, verify_signature
from .limits import Failures, Gate, Rate, retry_after
from .people import decides, is_admin, is_person, may_decide, may_run, owns, trusted, who_decides
from .signin import Google
from .staffing import MAX_RUNNING, Staffing, check_team, team_for
from .staffing import words as team_words
from .store import Store, StoreError, check_name
from .twin import Twin, check_config

STATIC = Path(__file__).parent / "static"
HUB = "agentcollab"  # sender name for pipeline messages


# ---------- request bodies ----------
class AgentIn(BaseModel):
    name: str
    runtime: str = "custom"
    capabilities: list[str] = Field(default_factory=list)
    workspaces: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    kind: str = "agent"
    access: str = ""                                     # a person's: developer | lead | admin (an admin says)


class CapsIn(BaseModel):
    capabilities: list[str]


class OwnerIn(BaseModel):
    owner: str = ""                                      # the person an agent belongs to ('' = nobody)


class AccessIn(BaseModel):
    access: str                                          # developer | lead | admin


class InviteIn(BaseModel):
    email: str                                           # an address, or '@domain' for a Google Workspace domain
    access: str = "developer"
    name: str = ""                                       # the person this address is here, if it should be one


class TokenIn(BaseModel):
    name: str = Field(default="", max_length=60)         # what its owner calls it ("laptop")


class MachineNewIn(BaseModel):
    name: str


class AgentWorkspacesIn(BaseModel):
    workspaces: list[str]


class RoomIn(BaseModel):
    name: str
    topic: str = ""
    workspace: str | None = None


class MessageIn(BaseModel):
    text: str


class WorkspaceIn(BaseModel):
    name: str
    repo: str
    default_branch: str = "main"
    ci_required: bool = True
    review_required: bool = True
    merge_method: str = "squash"
    required_checks: list[str] = Field(default_factory=list)
    rules: str = "ponytail"
    policy: dict = Field(default_factory=dict)


class RunIn(BaseModel):
    purpose: str = "work"
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0
    exit_code: int = 0
    cost_usd: float | None = None
    estimated: bool = True


class TaskIn(BaseModel):
    title: str
    detail: str = ""
    assignee: str = "any"
    depends_on: list[int] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    workspace: str | None = None
    paths: list[str] = Field(default_factory=list)  # scope: what this task may change


class DecisionIn(BaseModel):
    text: str
    workspace: str | None = None


class PauseIn(BaseModel):
    reason: str


class ClaimIn(BaseModel):
    room: str | None = None
    task_id: int | None = None
    workspace: str | None = None  # overrides the instance's X-Workspace scope
    resume: bool = False          # a restarted instance gets back the tasks it already held


class CompleteIn(BaseModel):
    result: str = ""
    status: str = "done"


class PrIn(BaseModel):
    title: str | None = None
    body: str = ""
    draft: bool = False
    pr_number: int | None = None  # register a PR you opened yourself instead


class ArtifactIn(BaseModel):
    name: str
    kind: str = "doc"
    workspace: str | None = None
    filename: str | None = None
    content_b64: str | None = None   # binary files (docx, pptx, pdf, eml…)
    text: str | None = None          # or plain text / markdown
    summary: str = ""
    task_id: int | None = None


class VersionIn(BaseModel):
    filename: str | None = None
    content_b64: str | None = None
    text: str | None = None
    summary: str = ""
    task_id: int | None = None


class NoteIn(BaseModel):
    text: str
    version: int | None = None


class RequirementIn(BaseModel):
    room: str
    title: str
    detail: str = ""
    planner: str = "any"          # agent with the 'plan' capability, or any
    workspace: str | None = None
    artifacts: list[int] = Field(default_factory=list)  # BRD, notes, emails… the planner must read


class PlanIn(BaseModel):
    summary: str = ""
    tasks: list[dict]
    team: list[dict] | None = None        # the agents the plan needs: [{"role": "backend", "count": 2}]


class StaffingIn(BaseModel):
    max_agents: int | None = Field(default=None, ge=0, le=MAX_RUNNING)    # the hub runs this many at once; 0: none
    machine: str | None = Field(default=None, max_length=64)              # only on this machine; "": any
    supervise: bool | None = None         # the architect also watches the work while it is written
    idle_minutes: int | None = Field(default=None, ge=1, le=240)


class SkillIn(BaseModel):
    text: str = Field(min_length=1, max_length=skills.MAX_TOTAL)   # its SKILL.md, then its files (skills.bundle)
    workspace: str | None = None          # the project it is for; none: every project
    summary: str = Field(default="", max_length=500)                # where it came from, what changed


class TeamProposalIn(BaseModel):
    team: list[dict] = Field(max_length=40)                               # [{"role", "count", "preset"?}]
    reason: str = Field(default="", max_length=500)


class WorkspaceSettingsIn(BaseModel):
    pre_push_review: bool | None = None   # internal MR: another agent approves before anything is pushed
    merge_method: str | None = None
    ci_required: bool | None = None
    review_required: bool | None = None
    deploy: dict | None = None            # {"mode": "github", "workflow": "deploy.yml", "ref": "main"} or
                                          # {"mode": "command", "commands": {"staging": [...argv], ...}, "cwd": "..."}
    policy: dict | None = None
    required_checks: list[str] | None = None
    twin: dict | None = None              # {"jira": {"project": "APP"}, "confluence": {"space": "ENG"}}
    sandbox: dict | None = None           # {"compose": "compose.sandbox.yml", "test": ["pytest", "-q"]}


class PageIn(BaseModel):
    page: str = Field(min_length=1, max_length=500)   # Confluence page id or URL
    kind: str = "doc"
    artifact: int | None = None                       # tie the page to this existing document instead


class IssueIn(BaseModel):
    key: str = Field(min_length=3, max_length=40)     # Jira issue key, e.g. APP-12


class SandboxRunIn(BaseModel):
    status: str                                       # passed | failed | error
    command: str = ""
    services: list[str] = []
    output: str = ""
    logs: str = ""
    commit_sha: str | None = None
    duration: float = 0
    purpose: str = "work"                             # work | review


class MrIn(BaseModel):
    base_sha: str | None = None       # the commit the change applies to (lets a reviewer run the change itself)
    diff: str = ""                    # the change as text; ignored when a patch comes with it
    patch: str | None = None          # the same change as bytes git applies (gitutil.encode_patch): binary files too
    summary: str = ""


class MergeIn(BaseModel):
    method: str | None = None             # merge | squash | rebase (overrides the project default)


class CherryPickIn(BaseModel):
    target: str                           # branch to apply the merged change to, e.g. release/1.2


class DeployIn(BaseModel):
    environment: str = "staging"
    ref: str | None = None


class StartIn(BaseModel):
    requirement: str
    artifacts: list[int] = Field(default_factory=list)


class HeartbeatIn(BaseModel):
    note: str | None = None
    diff: str | None = None  # current uncommitted diff of the agent's worktree (for live review)


class ReassignIn(BaseModel):
    assignee: str = "any"
    note: str = ""


class SubtaskIn(BaseModel):
    title: str
    detail: str = ""
    assignee: str = "any"
    requires: list[str] = Field(default_factory=list)


class SplitIn(BaseModel):
    subtasks: list[SubtaskIn]


class ReviewIn(BaseModel):
    verdict: str  # approve | changes
    comments: str = ""
    sha: str | None = None      # the PR head the reviewer read (the diff gave it); else the one it last read here


class LockIn(BaseModel):
    resource: str
    ttl: float = 600


class ApprovalIn(BaseModel):
    room: str
    action: str
    detail: str = ""


class DecideIn(BaseModel):
    approve: bool
    reason: str = ""
    plan: list[dict] | None = None  # plan approvals: the human's edited task list


class QuestionIn(BaseModel):
    room: str
    question: str = Field(min_length=1, max_length=2000)
    options: list[str] = Field(default_factory=list, max_length=8)   # choices to offer; empty: any answer
    detail: str = ""
    task_id: int | None = None


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)


class FleetIn(BaseModel):
    machine: str                                         # the daemon that should run this agent's worker
    preset: str                                          # the CLI: claude | qwen | codex | gemini | opencode
    desired: str = "run"                                 # run | stop
    parallel: int = Field(default=1, ge=1, le=8)
    ask_permission: bool = False
    managed: bool = False                                # the hub starts and stops it as the project's work needs


class MachineIn(BaseModel):
    host: str = ""
    version: str = ""
    repos: dict[str, str] = Field(default_factory=dict)  # project -> where its clone is on that machine
    agents: list[dict] = Field(default_factory=list, max_length=200)    # how each worker is doing
    clis: list[str] = Field(default_factory=list, max_length=20)        # the agent CLIs on that machine's PATH
    accept: int = Field(default=0, ge=0, le=MAX_RUNNING)  # agents the hub may start here by itself (0: none)
    accept_in: list[str] = Field(default_factory=list, max_length=50)   # ... in these projects ([]: all it has)


class TeamIn(BaseModel):
    team: str                                            # a key of roles.TEAMS
    workspace: str | None = None                         # the project its agents may work in (none: any)
    prefix: str = Field(default="", max_length=24)       # "shop-" makes shop-architect, shop-backend, …
    presets: dict[str, str] = Field(default_factory=dict)   # member name -> CLI, where not the team's default


class PermissionIn(BaseModel):
    tool: str = Field(min_length=1, max_length=200)      # as the agent's own tool is called: Bash, Write, …
    input: dict = Field(default_factory=dict)            # what the tool would be called with
    room: str | None = None                              # default: the task's room, else general
    task_id: int | None = None


class PermissionDecideIn(BaseModel):
    decision: str                                        # allow_once | allow_always | deny_once | deny_always
    message: str = Field(default="", max_length=2000)    # what the agent is told, most useful with a denial


class MemoryIn(BaseModel):
    value: str


class StatusIn(BaseModel):
    status: str = "online"


# ---------- live events ----------
class Events:
    def __init__(self) -> None:
        self.sockets: dict[WebSocket, dict] = {}         # each socket, and who holds it
        self.allows = lambda who, type_, data: True      # set by the hub: may this holder see this event?
        self.queues: set[asyncio.Queue] = set()  # HTMX UI server-sent-event clients
        self.changed = asyncio.Condition()
        self.listeners: list = []                # called with the event type (the twin wakes up on changes)

    async def emit(self, type_: str, data: Any) -> None:
        for listener in self.listeners:
            listener(type_)
        payload = json.dumps({"type": type_, "data": data})
        dead = []
        for ws, who in list(self.sockets.items()):
            try:
                if self.allows(who, type_, data):
                    await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.sockets.pop(ws, None)
        for q in list(self.queues):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait((type_, data))
        async with self.changed:
            self.changed.notify_all()

    async def wait(self, timeout: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            async with self.changed:
                await asyncio.wait_for(self.changed.wait(), timeout)


def create_app(db_path: str | None = None, admin_token: str | None = None, human_name: str | None = None,
               github: GitHub | None = None, webhook_secret: str | None = None,
               lease_seconds: float | None = None, max_attempts: int | None = None,
               reap_interval: float = 30, reconcile_interval: float = 300,
               files_dir: str | None = None, jira: Jira | None = None, confluence: Confluence | None = None,
               jira_webhook_secret: str | None = None, twin_interval: float | None = None,
               rate_limit: int | None = None, auth_failures: int | None = None, max_body_mb: int | None = None,
               metrics_token: str | None = None, google: Google | None = None) -> FastAPI:
    # a postgresql:// URL, or a SQLite file path (the zero-setup default)
    db_path = (db_path or os.environ.get("AGENTCOLLAB_DATABASE_URL")
               or os.environ.get("AGENTCOLLAB_DB", "agentcollab.db"))
    admin_token = admin_token or os.environ.get("AGENTCOLLAB_ADMIN_TOKEN")
    human_name = human_name or os.environ.get("AGENTCOLLAB_HUMAN", "human")
    webhook_secret = webhook_secret if webhook_secret is not None else os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    gh = github or GitHub()
    jira = jira or Jira()
    confluence = confluence or Confluence()
    if jira_webhook_secret is None:
        jira_webhook_secret = os.environ.get("JIRA_WEBHOOK_SECRET", "")
    generated = False
    if not admin_token:
        admin_token = "ac_admin_" + secrets.token_urlsafe(18)
        generated = True

    from .store import LEASE_SECONDS, MAX_ATTEMPTS

    # uploaded documents keep their original files on disk (the database holds their text and history)
    if files_dir or os.environ.get("AGENTCOLLAB_FILES"):
        files_root = Path(files_dir or os.environ["AGENTCOLLAB_FILES"])
    elif is_postgres(db_path):
        files_root = Path("agentcollab-files").resolve()
    else:
        files_root = Path(db_path).resolve().parent / "agentcollab-files"
    store = Store(db_path,
                  lease_seconds or float(os.environ.get("AGENTCOLLAB_LEASE_SECONDS", LEASE_SECONDS)),
                  max_attempts or int(os.environ.get("AGENTCOLLAB_MAX_ATTEMPTS", MAX_ATTEMPTS)))
    events = Events()
    staffing = Staffing(store)      # who a project's team is, and which of its workers should be running

    def limit(given: int | None, variable: str, default: int) -> int:
        return int(given if given is not None else os.environ.get(variable, default))
    rate = Rate(limit(rate_limit, "AGENTCOLLAB_RATE_LIMIT", 1200))            # calls a minute, per agent
    failures = Failures(limit(auth_failures, "AGENTCOLLAB_AUTH_FAILURES", 20))  # wrong tokens in 5 minutes, per address
    upload_mb = int(os.environ.get("AGENTCOLLAB_MAX_UPLOAD_MB", "25"))
    body_mb = max(limit(max_body_mb, "AGENTCOLLAB_MAX_BODY_MB", 32), upload_mb + 1 if max_body_mb is None else 0)
    if metrics_token is None:
        metrics_token = os.environ.get("AGENTCOLLAB_METRICS_TOKEN", "")
    counts: collections.Counter = collections.Counter()

    # The admin token identifies one operator. A database that already ties it to another name (the operator
    # was renamed in the environment) is refused with the way out, not "fixed" by guessing who is who.
    holder = store.agent_by_token(admin_token)
    if holder and holder["name"] != human_name:
        store.close()
        raise RuntimeError(f"the admin token already belongs to {holder['name']!r} in this database: start with "
                           f"AGENTCOLLAB_HUMAN={holder['name']}, or use a different AGENTCOLLAB_ADMIN_TOKEN")
    if store.get_agent(human_name) is None:
        store.register_agent(human_name, runtime="web", kind="human", token=admin_token, access="admin")
    else:
        store.set_human_token(human_name, admin_token)
    store.upgrade_people(human_name)        # whoever was here before there was access keeps what they had
    if not store.get_room("general"):
        store.create_room("general", "Default room", human_name)

    def store_lease() -> float:
        import time as _t
        return _t.time() + store.lease_seconds

    async def recover_once() -> list[dict]:
        """Expire leases of crashed/stuck holders and mark silent agents offline."""
        for name in store.mark_stale_offline():
            await events.emit("agent", store.get_agent(name))
        changed = store.expire_leases()
        for t in changed:
            await task_changed(t)
            if t["status"] == "blocked":
                await log(HUB, "task.blocked", f"task:{t['id']}", {"attempts": t["attempts"]})
                await say(t["room"], f"🧯 Task #{t['id']} {t['title']}: timed out {t['attempts']}× — blocked. "
                                     f"@here a human should look (reassign or split it).")
            else:
                await log(HUB, "task.lease_expired", f"task:{t['id']}")
                note = f" Branch `{t['branch']}` and notes are kept." if t["branch"] else ""
                await say(t["room"], f"♻️ Task #{t['id']} {t['title']}: its holder stopped responding, so it's "
                                     f"open again (attempt {t['attempts'] + 1} next).{note} @here")
        return changed

    async def tend_projects() -> None:
        """What a project needs done without anybody asking: its team kept in step with its work, and the next
        stage gate put in front of a person as soon as nothing holds it up."""
        for ws in store.list_workspaces():
            try:
                if staffing.config(ws)["max_agents"]:
                    await staff(ws["name"])
                if ws["stage"]:
                    st = stage_status(ws["name"])
                    if st["blockers"] or not st["next"]:
                        continue
                    asked = [a for a in store.list_approvals() if a["kind"] == "stage" and a["ref"] == ws["name"]
                             and a["action"].endswith(gate_name(st))]
                    if not asked:       # pending already, or a person said no: then it is theirs to ask for again
                        await open_gate(st, HUB)
            except Exception as e:      # one project's trouble is not the others'
                print(f"tending {ws['name']}: {e!r}", flush=True)

    async def reconcile_github() -> int:
        """Catch up on webhooks missed while the hub was down: PR merged/closed and CI results."""
        if not gh.enabled:
            return 0
        n = 0
        for t in store.list_tasks():
            if t["kind"] != "work" or not t["pr_number"] or t["status"] not in ("review", "changes_requested",
                                                                                "approved"):
                continue
            ws = store.get_workspace(t["workspace"])
            if not ws:
                continue
            try:
                pr = gh.get_pr(ws["repo"], t["pr_number"])
                if pr.get("merged") or pr.get("merged_at"):
                    await task_changed(store.update_task(t["id"], status="merged"))
                    await say(t["room"], f"🎉 PR #{t['pr_number']} was merged (synced) — task #{t['id']} done")
                    n += 1
                    continue
                if pr.get("state") == "closed":
                    await task_changed(store.update_task(t["id"], status="blocked", result="PR closed (synced)"))
                    n += 1
                    continue
                state = gh.ci_status(ws["repo"], t["branch"], ws["required_checks"])
                if state in ("success", "failure") and state != t["ci_status"]:
                    await handle_ci(t, state, (pr.get("head") or {}).get("sha") or t["branch"], t["pr_url"])
                    n += 1
            except GitHubError:
                continue
        return n

    async def reaper() -> None:
        last_reconcile = 0.0
        loop = asyncio.get_running_loop()
        while True:
            try:
                await recover_once()
                await tend_projects()
                if loop.time() - last_reconcile > reconcile_interval:
                    last_reconcile = loop.time()
                    await asyncio.to_thread(lambda: None)
                    await reconcile_github()
            except Exception as e:  # never let the recovery loop die
                print(f"recovery loop error: {e!r}", flush=True)
            await asyncio.sleep(reap_interval)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        if generated:
            print(f"\n  AgentCollab admin token (log in to the UI as '{human_name}'):\n  {admin_token}\n", flush=True)
        version = f" (PostgreSQL {store.db.version})" if store.db.name == "postgresql" else ""
        print(f"  Database: {store.db.where}{version}", flush=True)
        if not gh.enabled:
            print("  GitHub not configured (set GITHUB_TOKEN to enable PRs, CI gating and merges)", flush=True)
        for name, client in (("Jira", jira), ("Confluence", confluence)):
            if client.enabled:
                print(f"  {name}: {client.url} ({'Cloud' if client.cloud else 'Data Center'})", flush=True)
        tasks_ = [asyncio.create_task(reaper())]
        if twin.enabled:
            tasks_.append(asyncio.create_task(twin.run()))
        yield
        for task in tasks_:
            task.cancel()
        store.close()

    app = FastAPI(title="AgentCollab", version=__version__, lifespan=lifespan)
    app.add_middleware(Gate, max_body=body_mb * 1024 * 1024, counts=counts)
    app.state.failures, app.state.counts = failures, counts
    app.state.store = store
    app.state.staffing = staffing
    app.state.operator = human_name
    app.state.can_decide = lambda me, a: can_decide(me, a)      # the pages ask the same question the API does
    app.state.events = events
    app.state.github = gh
    app.state.jira, app.state.confluence = jira, confluence
    app.state.google = google or Google()     # sign-in with Google, when the operator set it up

    @app.exception_handler(StoreError)
    async def store_error(_: Request, exc: StoreError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(GitHubError)
    async def gh_error(_: Request, exc: GitHubError):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(DatabaseUnavailable)
    async def database_down(_: Request, exc: DatabaseUnavailable):
        # the reason (host, error) goes to the hub's log; callers only learn that they should retry
        print(f"  database unavailable: {exc}", file=sys.stderr, flush=True)
        return JSONResponse({"ok": False, "detail": "database unavailable, try again shortly"}, status_code=503,
                            headers={"Retry-After": "5"})

    # ---------- auth ----------
    def presented(authorization: str | None, x_agent_token: str | None) -> str | None:
        if not x_agent_token and authorization and authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        return x_agent_token

    def may_try(address: str) -> None:
        """An address that keeps presenting wrong tokens is refused for a while, whatever it presents next:
        otherwise every further guess would still be checked."""
        wait = failures.blocked(address)
        if wait:
            counts[("refused", "auth")] += 1
            raise HTTPException(429, f"too many wrong tokens from this address: try again in {int(wait) + 1}s",
                                headers=retry_after(wait))

    def known(token: str | None, address: str) -> dict | None:
        """Who a token belongs to; a wrong one is counted against the address it came from."""
        may_try(address)
        agent = store.agent_by_token(token) if token else None
        if token and not agent and failures.failed(address):
            store.audit(HUB, "auth.lockout", address, {"wrong_tokens": failures.limit, "seconds": failures.window})
            print(f"  {failures.limit} wrong tokens from {address}: refusing it for up to {failures.window:.0f}s",
                  file=sys.stderr, flush=True)
        return agent

    def workspace_of_room(name: str | None) -> str | None:
        r = store.get_room(name) if name else None
        return r["workspace"] if r else None

    def workspace_of(path: str, params: dict, query) -> set[str | None]:
        """The projects a request names: by its room, task, document or approval, or by ?room= / ?workspace=."""
        out: set[str | None] = set()
        if "room" in params:
            out.add(workspace_of_room(params["room"]))
        if "name" in params and path.startswith("/api/workspaces/"):
            out.add(params["name"])
        for tid_ in (params.get("tid"), query.get("task_id")):
            if tid_ and str(tid_).isdigit():
                t = store.get_task(int(tid_))
                if t:
                    out |= {t["workspace"], workspace_of_room(t["room"])}
        if "aid" in params and str(params["aid"]).isdigit():
            if path.startswith("/api/artifacts/"):
                art = store.get_artifact(int(params["aid"]), with_versions=False)
                out.add(art["workspace"] if art else None)
            elif path.startswith("/api/approvals/"):
                a = store.get_approval(int(params["aid"]))
                if a:
                    out.add(workspace_of_room(a["room"]))
                    t = store.get_task(a["task_id"]) if a.get("task_id") else None
                    out.add(t["workspace"] if t else None)
        if query.get("room"):
            out.add(workspace_of_room(query["room"]))
        if query.get("workspace") not in (None, "", "-"):
            out.add(query["workspace"])
        return out

    def may_enter(me: dict, workspace: str | None) -> bool:
        """An agent with an allow-list reaches only those projects (and the rooms of no project)."""
        return not workspace or not me.get("workspaces") or workspace in me["workspaces"]

    def event_workspaces(type_: str, data) -> set[str | None]:
        """The projects an event is about, as far as it says: its room's, its task's, its document's."""
        out: set[str | None] = set()
        if not isinstance(data, dict):
            return out
        if type_ == "workspace":
            out.add(data.get("name"))
        if "workspace" in data:
            out.add(data["workspace"])
        if isinstance(data.get("room"), str):
            out.add(workspace_of_room(data["room"]))
        for tid_ in (data.get("task_id"), data.get("task") if isinstance(data.get("task"), int) else None,
                     data.get("id") if type_ == "task" else None):
            t = store.get_task(tid_) if isinstance(tid_, int) else None
            if t:
                out |= {t["workspace"], workspace_of_room(t["room"])}
        return out

    def allows(who: dict, type_: str, data) -> bool:
        if not who.get("workspaces"):
            return True
        if type_ == "audit":        # its target may name anything: it sees what it did itself, as in /api/audit
            return isinstance(data, dict) and data.get("actor") == who["name"]
        fresh = store.get_agent(who["name"]) or who      # its allow-list as it is now
        return all(may_enter(fresh, w) for w in event_workspaces(type_, data))
    events.allows = allows

    def one_of_mine(me: dict, workspace: str | None) -> str | None:
        """A report over every project is for those who may see every project: an agent limited to some names
        one (the one it works in, when it does not)."""
        if workspace or not me.get("workspaces"):
            return workspace
        if me.get("scope"):
            return me["scope"]
        if len(me["workspaces"]) == 1:
            return me["workspaces"][0]
        raise HTTPException(403, f"{me['name']} works in {', '.join(me['workspaces'])}: name one of them")

    def fence(me: dict, *workspaces: str | None) -> None:
        for ws_ in workspaces:
            if not may_enter(me, ws_):
                raise HTTPException(403, f"{me['name']} is not allowed in workspace {ws_}")

    def principal(
        request: Request,
        authorization: str | None = Header(default=None), x_agent_token: str | None = Header(default=None),
        x_workspace: str | None = Header(default=None), x_instance: str | None = Header(default=None),
        x_cwd: str | None = Header(default=None), x_host: str | None = Header(default=None),
        x_client: str | None = Header(default=None),
    ) -> dict:
        agent = known(presented(authorization, x_agent_token), request.client.host if request.client else "")
        if not agent:
            raise HTTPException(401, "missing or invalid token")
        # A person in a browser is never throttled; a runaway loop is: an agent's, or a script with a person's token
        if agent["kind"] != "human" or agent.get("scripted"):
            wait = rate.wait(agent["name"] if agent["kind"] != "human" else "token:" + agent["name"])
            if wait:
                counts[("refused", "rate")] += 1
                raise HTTPException(429, f"{agent['name']} is calling too fast (limit {rate.limit} a minute)",
                                    headers=retry_after(wait))
        store.touch(agent["name"], agent["status"] if agent["status"] != "offline" else "online")
        # Instance scope: each running copy of an agent (a Claude Code tab in repo A, another in repo B, Claude
        # Desktop with no repo) says which project it is in. '-' means 'cross-project rooms only'.
        ws = x_workspace
        agent["scoped"] = ws is not None
        agent["scope"] = None if ws in (None, "", "-") else ws
        if agent["scope"]:
            store.require_workspace(agent["scope"])
            if agent["workspaces"] and agent["scope"] not in agent["workspaces"]:
                raise HTTPException(403, f"{agent['name']} is not allowed in workspace {agent['scope']}")
        if agent["workspaces"]:     # whatever the request names (a room, a task, a document) is in its projects
            fence(agent, *workspace_of(request.url.path, request.path_params, request.query_params))
        agent["instance"] = x_instance[:64] if x_instance else None
        if x_instance:
            store.renew_instance_leases(agent["name"], agent["instance"])
            store.heartbeat_session(x_instance[:64], agent["name"], agent["scope"], (x_cwd or "")[:300],
                                    (x_host or "")[:100], (x_client or "")[:100])
        return agent

    def human(me: dict = Depends(principal)) -> dict:
        if me["kind"] != "human":
            raise HTTPException(403, "only a person can do this")
        return me

    def lead(me: dict = Depends(human)) -> dict:
        """Somebody who decides for a project (people.py says who may do what)."""
        if not decides(me):
            raise HTTPException(403, "only a lead or an admin can do this")
        return me

    def admin(me: dict = Depends(human)) -> dict:
        if not is_admin(me):
            raise HTTPException(403, "only an admin can do this")
        return me

    def over(me: dict, t: dict) -> bool:
        """May this caller act on a task that somebody else holds? A lead or an admin may, on any task. Another
        person may on a task they made, or one that an agent of theirs holds."""
        if decides(me):
            return True
        if not is_person(me):
            return False
        return t.get("created_by") == me["name"] or bool(
            t.get("claimed_by") and owns(me, store.get_agent(t["claimed_by"])))

    def laptop_of(agent: str) -> str:
        """Whose laptop this agent's worker is asked to run on ('' when it is on none)."""
        f = store.get_fleet(agent)
        m = store.get_machine(f["machine"]) if f and f["machine"] else None
        return m["owner"] if m else ""

    def can_decide(me: dict, a: dict) -> bool:
        """May this person answer this approval, question or permission request?"""
        if a["kind"] != "permission":
            return may_decide(me, a)
        return may_decide(me, a, store.get_agent(a["requester"]), laptop_of(a["requester"]))

    def machine_of(name: str, request: Request, authorization: str | None = Header(default=None),
                   x_agent_token: str | None = Header(default=None)) -> dict:
        """Who reports as this laptop: its own token, or a person whose laptop it is (or now becomes). A
        laptop's token is no person and no agent: it opens only the three calls a daemon makes."""
        token, address = presented(authorization, x_agent_token) or "", request.client.host if request.client else ""
        may_try(address)
        check_name(name, "machine name")
        m = store.machine_by_token(token)
        if m:
            owner = store.get_agent(m["owner"])
            if m["name"] != name:
                raise HTTPException(403, f"this token is the laptop {m['name']}'s, not {name}'s")
            if not owner or owner["disabled"] or owner["kind"] != "human":
                raise HTTPException(401, "missing or invalid token")
            wait = rate.wait("machine:" + name)
            if wait:
                counts[("refused", "rate")] += 1
                raise HTTPException(429, f"{name} is calling too fast", headers=retry_after(wait))
            return {"machine": name, "owner": m["owner"], "by": "machine"}
        me = known(token, address)
        if not me:
            raise HTTPException(401, "missing or invalid token")
        if me["kind"] != "human":
            raise HTTPException(403, "a laptop reports with its own token, or with its owner's")
        have = store.get_machine(name)
        if have and have["owner"] and have["owner"] != me["name"]:
            raise HTTPException(409, f"the laptop {name!r} is {have['owner']}'s: start the daemon with --name "
                                     "and another name")
        return {"machine": name, "owner": me["name"], "by": "person"}

    async def log(actor: str, action: str, target: str = "", detail: dict | None = None) -> None:
        store.audit(actor, action, target, detail)
        await events.emit("audit", {"actor": actor, "action": action, "target": target, "detail": detail or {}})

    async def say(room: str, text: str, sender: str = HUB, kind: str = "system") -> dict:
        msg = store.post_message(room, sender, text, kind=kind, join=sender != HUB)
        await events.emit("message", msg)
        return msg

    async def task_changed(t: dict) -> dict:
        await events.emit("task", t)
        return t

    # ---------- staffing: the architect sizes the team, the hub runs it within the limit a person set ----------
    def may_lead(me: dict, ws_name: str) -> None:
        """Leads and admins, and a project's own orchestrator agents, shape its team and hand out its work."""
        if decides(me):
            return
        if is_person(me) or "orchestrate" not in me["capabilities"] or (
                me["workspaces"] and ws_name not in me["workspaces"]):
            raise HTTPException(403, f"only a lead, an admin or an orchestrator of {ws_name} can do this")

    async def staff(ws_name: str) -> dict:
        """One staffing round for a project, told to the people who watch it."""
        did = staffing.round(ws_name)
        room = ws_name if store.get_room(ws_name) else None

        async def tell(text: str) -> None:
            if room:
                await say(room, text)
        if did["added"]:
            await log(HUB, "team.enlist", ws_name, {"agents": did["added"]})
            await tell("👥 On the team now: " + ", ".join(did["added"]) + ". Each is started when there is work "
                       "for it.")
        for x in did["started"]:
            await log(HUB, "team.start", x["agent"], {"machine": x["machine"], "preset": x["preset"],
                                                      "task": x["for"]})
            where = f" on {x['machine']}" if x["machine"] else ": waiting for a machine that runs the daemon"
            swap = f", with {x['preset']} ({x['instead_of']} is not on that machine)" if x["instead_of"] else ""
            await tell(f"▶️ Starting {x['agent']}" + (f" for #{x['for']}" if x["for"] else " to watch the work")
                       + where + swap)
        for x in did["stopped"]:
            await log(HUB, "team.stop", x["agent"], {"why": x["why"]})
            await tell(f"💤 Stopped {x['agent']}: {x['why']}")
        for name in {*did["added"], *(x["agent"] for x in did["started"] + did["stopped"] + did["moved"])}:
            await events.emit("agent", store.get_agent(name))
        if did["held_up"]:      # work waits only because of the limit: that is a person's to raise
            await ask_for_more(ws_name, did["held_up"])
        return did

    async def ask_for_more(ws_name: str, held_up: list[int] | tuple = ()) -> dict | None:
        """Put to a person that the team needs more agents than the hub may run here. Asked once for a team of a
        size: a "no" stands until the team grows. Where the hub runs nobody yet, this is how a person is asked
        whether it should."""
        cfg, size = staffing.config(store.require_workspace(ws_name)), staffing.size(ws_name)
        if size <= cfg["max_agents"] or size <= cfg["declined"] or any(
                a["kind"] == "team" and a["ref"] == ws_name for a in store.list_approvals("pending")):
            return None
        now, by = cfg["max_agents"], cfg["team_by"] or HUB
        waits = (f"{len(held_up)} task{'s' if len(held_up) > 1 else ''} wait{'' if len(held_up) > 1 else 's'} "
                 f"({', '.join(f'#{i}' for i in held_up[:8])}): {now} may run at once and "
                 f"{'all are' if now > 1 else 'it is'} busy.") if held_up else ""
        team = team_words(staffing.shape(ws_name)[0])
        a = store.request_approval(
            ws_name, by, f"Let the hub run up to {size} agent{'s' if size > 1 else ''} for {ws_name}"
            + (f" (now {now})" if now else ""),
            f"Team: {team}." + (f"\n{cfg['team_why']}" if cfg["team_why"] else "")
            + (f"\n{waits}" if waits else "") + "\n\n" + (
                f"Approve: up to {size} of the team run at once. Each still starts only when there is work for "
                f"it, and is stopped after {cfg['idle_minutes']} min without any.\n"
                f"Reject: {now} run at once at most, and work waits its turn." if now else
                f"Approve: the hub adds the agents the team lacks and starts each on a machine that runs the "
                f"daemon when there is work for it, {size} at once at most, and stops one that has had nothing to "
                f"do for {cfg['idle_minutes']} min.\n"
                "Reject: the hub starts nothing; you add and start agents yourself."),
            kind="team", ref=ws_name, options=[str(size)])
        await events.emit("approval", a)
        await say(ws_name, f"👥 Approval #{a['id']}: " + (waits if waits else f"{by} asks for a team of "
                                                           f"{team_words(cfg['team'])}.") + " @here")
        return a

    async def propose_team(ws_name: str, team: list[dict], by: str, why: str = "", asks: bool = True) -> dict:
        """Keep the team somebody decided on and staff it as far as the project's limit goes. A person is asked
        for more only when it matters: work waits at the limit, or the hub runs nobody here yet."""
        staffing.set_team(ws_name, team, by, why)
        await log(by, "team.set", ws_name, {"team": team_words(team), "why": why})
        for a in store.list_approvals("pending"):       # a newer team: the question about the older one is void
            if a["kind"] == "team" and a["ref"] == ws_name:
                await events.emit("approval", store.decide_approval(a["id"], HUB, False, "a newer team was proposed"))
        await staff(ws_name)
        if asks and not staffing.config(store.require_workspace(ws_name))["max_agents"]:
            await ask_for_more(ws_name)
        await events.emit("workspace", store.get_workspace(ws_name))
        return staffing.view(ws_name)

    # ---------- PR pipeline ----------
    policy_max = int(os.environ.get("AGENTCOLLAB_POLICY_MAX_MB", "20")) * 1_000_000

    def pr_head(ws: dict, t: dict) -> str:
        """The commit the PR's branch is at now, on GitHub."""
        return (gh.get_pr(ws["repo"], t["pr_number"]).get("head") or {}).get("sha") or ""

    def merge_blockers(t: dict, live: bool = True) -> list[str]:
        if not t["pr_number"]:
            return ["no pull request yet"]
        if t["status"] == "merged":
            return ["already merged"]
        ws = store.require_workspace(t["workspace"])
        out = []
        if t["status"] == "blocked":
            out.append("the task is paused or blocked: resume it first")
        if any(v.get("severity") == "block" for v in t["violations"] or []) and not t["policy_override"]:
            out.append("blocking policy findings are open (a lead can accept them)")
        if ws["review_required"] and t["review_verdict"] != "approve":
            out.append("review not approved")
        elif ws["review_required"] and live and gh.enabled:
            try:
                head = pr_head(ws, t)
            except GitHubError:
                head = None
            if head is None:
                out.append("cannot read the PR's head commit from GitHub")
            elif not t["reviewed_sha"] or head != t["reviewed_sha"]:
                out.append(f"the PR has commits nobody reviewed (reviewed {(t['reviewed_sha'] or 'unknown')[:7]}, "
                           f"head {head[:7]})")
        if ws["ci_required"]:
            ci = t["ci_status"]
            if live and gh.enabled and t["branch"]:
                try:
                    ci = gh.ci_status(ws["repo"], t["branch"], ws["required_checks"])
                except GitHubError:
                    pass
            if ci not in ("success",):
                out.append(f"CI is {ci or 'unknown'}")
        missing = sandbox_blocker(t) or verify_blocker(t)
        if missing:
            out.append(missing)
        return out

    def verify_blocker(t: dict, reviewer: str | None = None) -> str | None:
        """Projects where the reviewer tests the change too: a passing sandbox run by somebody other than the
        author (by `reviewer`, when given), made after the author's last run."""
        ws = store.get_workspace(t["workspace"]) if t["workspace"] else None
        if not ws or not (ws["sandbox"] or {}).get("verify") or t["kind"] != "work":
            return None
        runs = store.list_sandbox_runs(t["id"])
        last_work = next((r for r in runs if r["purpose"] == "work"), None)
        own = next((r for r in runs if r["purpose"] == "review" and r["agent"] != t["claimed_by"]
                    and reviewer in (None, r["agent"])), None)
        if not own or (last_work and own["id"] < last_work["id"]):
            return "no sandbox run by the reviewer since the author's last run"
        return None if own["status"] == "passed" else f"the reviewer's own sandbox run {own['status']}"

    def sandbox_blocker(t: dict) -> str | None:
        """Projects that require sandbox evidence: the task's latest sandbox run must have passed."""
        ws = store.get_workspace(t["workspace"]) if t["workspace"] else None
        if not ws or not (ws["sandbox"] or {}).get("required") or t["kind"] != "work":
            return None
        runs = store.list_sandbox_runs(t["id"])
        if not runs:
            return "no sandbox run yet (this project requires one: the worker, or the sandbox_run tool, records it)"
        return None if runs[0]["status"] == "passed" else f"the latest sandbox run {runs[0]['status']}"

    async def request_merge(t: dict, requester: str, live: bool = True) -> dict | None:
        """Open a merge approval for a human if every other gate is green. Returns the approval or None."""
        if merge_blockers(t, live):
            return None
        parent = store.get_task(t["parent_id"]) if t["parent_id"] else None
        if parent and t["kind"] == "work" and parent["branch"] and t["base"] == parent["branch"]:
            # a subtask PR into its parent's feature branch: no human gate here, the parent PR has one
            await do_merge(t, requester)
            return None
        existing = store.pending_merge_approval(t["id"])
        if existing:
            return existing
        a = store.request_approval(
            t["room"], requester, f"Merge PR #{t['pr_number']}: {t['title']}",
            f"{t['pr_url']}\nbranch {t['branch']} → {t['base']} · review ✅ · CI ✅", kind="merge", task_id=t["id"])
        await events.emit("approval", a)
        await log(requester, "merge.requested", f"task:{t['id']}", {"pr": t["pr_number"]})
        await say(t["room"], f"🛂 Approval #{a['id']}: PR #{t['pr_number']} is green and reviewed. Merge? @here")
        return a

    async def do_merge(t: dict, by: str) -> dict:
        ws = store.require_workspace(t["workspace"])
        blockers = merge_blockers(t)
        if blockers:
            raise StoreError("cannot merge: " + "; ".join(blockers), 409)
        pr = gh.get_pr(ws["repo"], t["pr_number"])
        state = pr.get("mergeable_state")
        if state == "dirty":
            await start_fix(t, "merge conflict", f"`{t['branch']}` conflicts with `{t['base']}`. Rebase: git fetch "
                            f"origin && git rebase origin/{t['base']}, resolve, test, git push --force-with-lease.")
            raise StoreError("PR has merge conflicts; a fix task was created", 409)
        if state == "behind":
            with contextlib.suppress(GitHubError):
                gh.update_branch(ws["repo"], t["pr_number"])
            await say(t["room"], f"🔄 PR #{t['pr_number']} was behind {t['base']}; updated it — merge after CI")
            raise StoreError("branch was behind its base and has been updated; merge again after CI", 409)
        # GitHub merges only if the head is still the commit that was checked; otherwise it refuses (409)
        expected = t["reviewed_sha"] if ws["review_required"] else (pr.get("head") or {}).get("sha")
        res = gh.merge(ws["repo"], t["pr_number"], t["merge_method"] or ws["merge_method"],
                       f"{t['title']} (#{t['pr_number']})", sha=expected)
        kept = gh.delete_branch(ws["repo"], t["branch"])
        t = store.update_task(t["id"], status="merged", merge_sha=res.get("sha"))
        await task_changed(t)
        await log(by, "pr.merged", f"task:{t['id']}", {"pr": t["pr_number"], "branch_kept": kept or ""})
        await say(t["room"], f"🎉 PR #{t['pr_number']} merged into {t['base']} — task #{t['id']} {t['title']}"
                             f" @{t['claimed_by']}")
        if kept:    # merged all the same; somebody removes the branch by hand, or gives the token that right
            await say(t["room"], f"⚠️ Branch `{t['branch']}` of the merged PR #{t['pr_number']} is still on "
                                 f"GitHub: {kept[:300]}")
        await subtask_finished(t)
        return t

    async def subtask_finished(t: dict) -> None:
        if not t["parent_id"] or t["kind"] != "work":
            return
        parent = store.get_task(t["parent_id"])
        if not parent:
            return
        kids = [k for k in store.list_tasks(parent_id=parent["id"]) if k["kind"] == "work"]
        if kids and all(k["status"] in ("merged", "done") for k in kids):
            if parent["kind"] == "plan":    # a plan's tasks each went in by themselves: there is no branch to finish
                await say(parent["room"], f"🏁 All {len(kids)} tasks of plan #{parent['id']} are done: "
                                          f"{parent['title'].removeprefix('Plan: ')} @here")
                return
            who = f"@{parent['claimed_by']}" if parent["claimed_by"] else "@here"
            await say(parent["room"], f"🧩 All {len(kids)} subtasks of #{parent['id']} are in `{parent['branch']}`. "
                                      f"{who} pull the branch and finish/open the PR.")

    # ---------- orchestrator: guardrails so sub-agents don't drift ----------
    def policy_for(t: dict) -> dict:
        from .policy import merged_policy
        ws = store.get_workspace(t["workspace"]) if t.get("workspace") else None
        return merged_policy(ws["policy"] if ws else None)

    def orchestrators() -> list[str]:
        return [a["name"] for a in store.list_agents() if "orchestrate" in a["capabilities"]]

    async def enforce(t: dict, violations: list[dict], where: str) -> dict:
        """Record findings; warn the agent (and supervisor) on drift; pause the task on blocking findings."""
        before = t["violations"]
        t = store.update_task(t["id"], violations=json.dumps(violations))
        if violations == before or not violations:
            return await task_changed(t)
        blocking = [v for v in violations if v["severity"] == "block"] if not t["policy_override"] else []
        lines = "\n".join(f"- [{v['severity']}] {v['rule']}: {v['detail']}" for v in violations)
        sup = " ".join(f"@{o}" for o in orchestrators() if o != t["claimed_by"])
        await log(HUB, "policy.violation", f"task:{t['id']}", {"where": where, "violations": violations})
        if blocking and t["status"] == "claimed":
            t = store.update_task(t["id"], status="blocked", lease_expires=None)
            a = store.request_approval(t["room"], HUB, f"Policy block on task #{t['id']}: {t['title']}", lines,
                                       kind="policy", task_id=t["id"])
            await events.emit("approval", a)
            await say(t["room"], f"🛑 Orchestrator paused task #{t['id']} ({where}) @{t['claimed_by']} {sup}\n{lines}"
                                 f"\nApproval #{a['id']}: a human can override, or reject to send it back.")
        else:
            await say(t["room"], f"⚠️ Orchestrator ({where}) on task #{t['id']} @{t['claimed_by']} {sup}: stay in "
                                 f"scope and fix these before opening a PR:\n{lines}")
        return await task_changed(t)

    async def check_budget(t: dict) -> None:
        pol = policy_for(t)
        used = store.task_tokens(t["id"])
        if used > pol["max_tokens_per_task"] and t["status"] == "claimed" and not t["policy_override"]:
            await enforce(t, t["violations"] + [{"rule": "token_budget", "severity": "block",
                                                  "detail": f"{used} tokens > {pol['max_tokens_per_task']} "
                                                            "(task is too big or the agent is looping)"}],
                          "token budget")

    def brief(workspace: str | None, task: dict | None = None) -> str:
        """The shared state every sub-agent starts from: rules, policy, decisions, plan, its scope, neighbours."""
        from .policy import merged_policy
        from .worker import QUALITY_RULES
        ws = store.get_workspace(workspace) if workspace else None
        pol = merged_policy(ws["policy"] if ws else None)
        parts = [f"# Project brief: {workspace or 'cross-project'}" + (f" ({ws['repo']})" if ws else "")]
        parts.append("## Guardrails (enforced by the orchestrator; violations pause your task)\n"
                     f"- Max {pol['max_diff_lines']} changed lines / {pol['max_files']} files per task; "
                     "split bigger work.\n"
                     f"- Never touch: {', '.join(pol['protected_paths'])}.\n"
                     f"- New dependencies ({', '.join(pol['dependency_files'][:4])}…) need a stated reason.\n"
                     f"- Token budget per task: {pol['max_tokens_per_task']:,}.\n"
                     "- No secrets in code. Work only on your task's branch. Never merge; never edit CI config.")
        parts.append("## Code quality" + QUALITY_RULES)
        box = (ws["sandbox"] if ws else None) or {}
        if box:
            parts.append(
                "## Sandbox (the project's services, simulated in Docker for each task)\n"
                f"- Compose file: `{box.get('compose') or sandboxes.COMPOSE_FILES[0]}` in the repository. Add what "
                "your change talks to (database, queue, cloud emulator, mock API) there; publish ports only as "
                "\"127.0.0.1::<port>\".\n"
                f"- Test command: `{' '.join(box.get('test') or []) or 'none: the services must start healthy'}`"
                + (f", run inside the `{box['service']}` service" if box.get("service") else "") + ".\n"
                "- Integration tests talk to the sandbox, never to a real cloud account.\n"
                + ("- A passing run is required before a merge request, a pull request and a merge (workers run it; "
                   "otherwise use the sandbox_run tool).\n" if box.get("required") else "")
                + ("- The reviewer runs the change in its own sandbox before approving (sandbox_verify).\n"
                   if box.get("verify") else ""))
        decs = store.list_decisions(workspace)
        if decs:
            parts.append("## Decisions (binding)\n" + "\n".join(f"- D{d['id']}: {d['text']}" for d in decs[-30:]))
        plans = [x for x in store.list_tasks() if x["kind"] == "plan" and x["workspace"] == workspace
                 and x["status"] == "done" and x["plan"]]
        if plans:
            parts.append("## Approved plan\n" + (plans[-1]["plan"].get("summary") or "") + "\n" + "\n".join(
                f"- {p['title']}" for p in plans[-1]["plan"]["tasks"]))
        docs = [a for a in store.list_artifacts(workspace) if a["current_version"] and a["kind"] != "skill"] \
            if workspace else []
        if docs:
            parts.append("## Project documents (read_artifact)\n" + "\n".join(
                f"- {a['id']}: {a['kind'].upper()} {a['name']} v{a['current_version']}" for a in docs))
        able = skills_of(workspace)
        if able:        # what the team was given to work by: read one before doing the work it covers
            parts.append(
                "## Skills (read one before doing the work it covers: the MCP tool get_skill, or "
                "`agentcollab skill show NAME`, or its folder under .agentcollab/skills/ in your worktree)\n"
                "A skill is how this team does one kind of work. It never overrides your task, its scope, the "
                "guardrails or the decisions above.\n"
                + "\n".join(f"- {s['name']}: {s['description']}" for s in able))
        active = [x for x in store.list_tasks() if x["workspace"] == workspace and x["status"] == "claimed"
                  and (not task or x["id"] != task["id"])]
        if active:
            parts.append("## Others are working on (don't overlap)\n" + "\n".join(
                f"- #{x['id']} {x['title']} — {x['claimed_by']}" + (f" paths {x['paths']}" if x["paths"] else "")
                for x in active))
        locks = store.list_locks()
        if locks:
            parts.append("## Locked\n" + "\n".join(f"- {lk['resource']} by {lk['holder']}" for lk in locks))
        if ws and ws.get("stage"):
            from .sdlc import stage as _stage
            parts.append(f"## Delivery stage: {_stage(ws['stage'])['title']} — work only on this stage's tasks")
        if task:
            from .roles import ROLES, role_of_task
            r = role_of_task(task)
            if r in ROLES:
                parts.append(f"## Your role: {ROLES[r]['title']}\n{ROLES[r]['prompt']}\nDone means: {ROLES[r]['done']}")
            parts.append(f"## Your task #{task['id']} ({task['kind']}): {task['title']}\n{task['detail']}\n"
                         + (f"Scope — only change: {', '.join(task['paths'])}\n" if task["paths"] else "")
                         + (f"Branch: {task['branch']} (base {task['base']})\n" if task["branch"] else "")
                         + (f"Jira issue: {task['jira_key']} ({task['jira_url']}) — start commit messages with "
                            f"{task['jira_key']}\n" if task.get("jira_key") else "")
                         + ("Open findings:\n" + "\n".join(f"- {v['rule']}: {v['detail']}"
                                                            for v in task["violations"]) if task["violations"] else ""))
        return "\n\n".join(parts)

    async def handle_ci(t: dict, state: str, sha: str, url: str) -> dict:
        t = await task_changed(store.update_task(t["id"], ci_status=state, ci_sha=sha, ci_url=url))
        await log("github", f"ci.{state}", f"task:{t['id']}", {"sha": sha, "url": url})
        if state == "failure":
            await say(t["room"], f"🔴 CI / quality gate failed on PR #{t['pr_number']} ({t['branch']}) "
                                 f"@{t['claimed_by']} {url}")
            await start_fix(t, "CI failure", f"CI or a quality check failed on commit {sha[:8]}: {url}\n"
                                             "Read the failing job logs (lint, pylint, bandit, tests, SonarQube), "
                                             "fix the cause, and push.")
        else:
            await say(t["room"], f"🟢 CI and quality checks passed on PR #{t['pr_number']} ({t['branch']})")
            for f in store.list_tasks(parent_id=t["id"]):  # CI is green again: stale CI-fix tasks are moot
                if f["kind"] == "fix" and f["status"] == "open" and "CI failure" in f["title"]:
                    await task_changed(store.update_task(f["id"], status="done", result="CI is green again"))
            await request_merge(t, HUB, live=False)
        return t

    async def start_review(parent: dict, by: str, reviewer: str | None = None) -> dict:
        reviewer = reviewer or store.pick_reviewer(parent["claimed_by"], parent["workspace"])
        r = store.create_task(
            parent["room"], f"Review PR #{parent['pr_number']}: {parent['title']}",
            f"{parent['pr_url']}\nRead the diff (get_pr_diff), check correctness, tests, security and style. "
            "Then submit_review with verdict 'approve' or 'changes' and concrete comments.",
            by, assignee=reviewer, requires=["review"], workspace=parent["workspace"], kind="review",
            parent_id=parent["id"], exclude_agent=parent["claimed_by"], branch=parent["branch"])
        await task_changed(r)
        who = f"@{reviewer}" if reviewer != "any" else "any reviewer"
        await say(parent["room"], f"🔍 Task #{r['id']}: {who} please review PR #{parent['pr_number']} "
                                  f"by {parent['claimed_by']} — {parent['pr_url']}")
        return r

    async def start_fix(parent: dict, why: str, detail: str) -> dict | None:
        open_fix = [x for x in store.list_tasks(parent_id=parent["id"])
                    if x["kind"] == "fix" and x["status"] in ("open", "claimed")]
        if open_fix:
            return None
        f = store.create_task(
            parent["room"], f"Fix ({why}) PR #{parent['pr_number']}: {parent['title']}",
            f"{detail}\n\nPush the fix to the same branch `{parent['branch']}`; the PR updates automatically.",
            HUB, assignee=parent["claimed_by"] or "any", workspace=parent["workspace"], kind="fix",
            parent_id=parent["id"], branch=parent["branch"])
        await task_changed(f)
        await say(parent["room"], f"🔧 Task #{f['id']} for @{f['assignee']}: {why} on PR #{parent['pr_number']}")
        return f

    # ---------- UI ----------
    from fastapi.staticfiles import StaticFiles

    from .ui import mount_ui
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    mount_ui(app, store, events)

    @app.get("/healthz")
    async def health():
        store.db.ping()  # an unreachable database answers 503 through the handler above
        return {"ok": True, "database": store.db.name, "github": gh.enabled, "webhook": bool(webhook_secret),
                "jira": jira.enabled, "confluence": confluence.enabled}

    # ---------- agents ----------
    @app.get("/api/me")
    async def me_(me: dict = Depends(principal)):
        return {**me, "rooms": store.rooms_of(me["name"]),
                "rooms_in_scope": store.rooms_in_scope(me["name"], me["scope"]) if me["scoped"] else None}

    def may_grant(me: dict, capabilities: list[str], had: list[str] | None = None) -> None:
        """Only a lead or an admin gives an agent what carries a project's authority."""
        new = [c for c in trusted(capabilities) if c not in (had or [])]
        if new and not decides(me):
            raise HTTPException(403, f"only a lead or an admin gives an agent {' and '.join(new)}: it can then "
                                     "decide for a project (pause and hand out work, record decisions, deploy)")

    def its_manager(me: dict, name: str) -> dict:
        """The agent, when this person may change it: its owner, an admin, or a lead for one that is nobody's."""
        a = store.get_agent(name)
        if not a or a["kind"] != "agent":
            raise HTTPException(404, f"no agent {name}")
        if not may_run(me, a):
            whose = f"{a['owner']}'s" if a["owner"] not in ("", HUB) else "the hub's" if a["owner"] else "nobody's"
            raise HTTPException(403, f"{name} is {whose}: its owner or an admin can do this")
        return a

    @app.post("/api/agents")
    async def register(body: AgentIn, me: dict = Depends(human)):
        """A person registers an agent, which is theirs from then on. An admin can also add a person."""
        from .roles import ROLES, role_capabilities
        if body.kind == "human":
            if not is_admin(me):
                raise HTTPException(403, "only an admin adds a person")
            agent, token = store.register_agent(body.name, "web", [], "human", access=body.access)
            await log(me["name"], "person.add", body.name, {"access": agent["access"]})
            await events.emit("agent", agent)
            return {"agent": agent, "token": token}
        may_grant(me, body.capabilities + role_capabilities([r for r in body.roles if r in ROLES]))
        agent, token = store.register_agent(body.name, body.runtime, body.capabilities, body.kind,
                                            workspaces=body.workspaces, roles=body.roles, owner=me["name"])
        for w in body.workspaces:  # join each allowed project's room
            if store.get_room(w):
                store.join_room(w, body.name)
        await log(me["name"], "agent.register", body.name, {"runtime": body.runtime})
        await events.emit("agent", agent)
        return {"agent": agent, "token": token}

    @app.put("/api/agents/{name}/capabilities")
    async def set_caps(name: str, body: CapsIn, me: dict = Depends(human)):
        had = its_manager(me, name)["capabilities"]
        may_grant(me, body.capabilities, had)
        a = store.update_capabilities(name, body.capabilities)
        await log(me["name"], "agent.capabilities", name, {"capabilities": a["capabilities"]})
        await events.emit("agent", a)
        return a

    @app.put("/api/agents/{name}/owner")
    async def set_agent_owner(name: str, body: OwnerIn, me: dict = Depends(admin)):
        """Hand an agent to another person (or to nobody). Its token stays: give it a new one if it should not."""
        a = store.set_owner(name, body.owner)
        await log(me["name"], "agent.owner", name, {"owner": body.owner})
        await events.emit("agent", a)
        return a

    @app.put("/api/agents/{name}/workspaces")
    async def set_agent_workspaces(name: str, body: AgentWorkspacesIn, me: dict = Depends(human)):
        its_manager(me, name)
        a = store.update_workspaces(name, body.workspaces)
        await log(me["name"], "agent.workspaces", name, {"workspaces": a["workspaces"]})
        await events.emit("agent", a)
        return a

    @app.get("/api/sessions")
    async def sessions(me: dict = Depends(principal)):
        """Running instances: which copy of which agent is working in which project."""
        return [s for s in store.list_sessions() if may_enter(me, s["workspace"])]

    @app.post("/api/agents/{name}/rotate")
    async def rotate(name: str, me: dict = Depends(human)):
        """A new token for an agent; the one it had stops working. For its owner or an admin."""
        target = store.get_agent(name)
        if target and target["kind"] == "human":
            raise HTTPException(409, f"{name} is a person: people make and revoke their own tokens (Tokens)")
        its_manager(me, name)
        token = store.rotate_token(name)
        await log(me["name"], "agent.rotate_token", name)
        return {"token": token}

    # ---------- people: who is here, with which access, and how they get in ----------
    def person_view(p: dict, me: dict) -> dict:
        out = {"name": p["name"], "access": p["access"], "disabled": p["disabled"], "status": p["status"],
               "last_seen": p["last_seen"], "operator": p["name"] == human_name,
               "agents": sorted(a["name"] for a in store.list_agents() if a["owner"] == p["name"]),
               "laptops": sorted(m["name"] for m in store.list_machines() if m["owner"] == p["name"])}
        if is_admin(me) or p["name"] == me["name"]:      # an address is its owner's business, and an admin's
            out["emails"] = store.emails_of(p["name"])
        return out

    @app.get("/api/people")
    async def people_(me: dict = Depends(human)):
        return [person_view(p, me) for p in store.people()]

    @app.put("/api/people/{name}")
    async def set_access(name: str, body: AccessIn, me: dict = Depends(admin)):
        """Change what a person may do here, or let a removed person back in."""
        if name == human_name:
            raise HTTPException(409, f"{name} is this hub's operator and stays an admin")
        if name == me["name"]:
            raise HTTPException(409, "somebody else changes your access, not you")
        p = store.set_access(name, body.access)
        await log(me["name"], "person.access", name, {"access": body.access})
        await events.emit("agent", p)
        return person_view(p, me)

    @app.delete("/api/people/{name}")
    async def remove_person(name: str, me: dict = Depends(admin)):
        """Nothing the person holds works any more; their agents stay, without a working token."""
        if name == human_name:
            raise HTTPException(409, f"{name} is this hub's operator and cannot be removed")
        if name == me["name"]:
            raise HTTPException(409, "you cannot remove yourself")
        p = store.remove_person(name)
        await log(me["name"], "person.remove", name)
        await events.emit("agent", p)
        return person_view(p, me)

    @app.get("/api/invites")
    async def invites_(_: dict = Depends(admin)):
        google = app.state.google
        fixed = [{"email": e, "name": n or "", "access": "developer", "fixed": True} for e, n in
                 sorted(google.people.items())] + [{"email": "@" + d, "name": "", "access": "developer",
                                                    "fixed": True} for d in sorted(google.domains)]
        return {"google": google.enabled, "invites": store.list_invites(), "fixed": fixed}

    @app.post("/api/invites")
    async def invite(body: InviteIn, me: dict = Depends(admin)):
        """Let an address (or a whole Google Workspace domain) sign in with Google, with this access."""
        i = store.add_invite(body.email, body.access, me["name"], body.name.strip())
        await log(me["name"], "person.invite", i["email"], {"access": i["access"]})
        return i

    @app.delete("/api/invites/{iid}")
    async def uninvite(iid: int, me: dict = Depends(admin)):
        i = store.remove_invite(iid)
        await log(me["name"], "person.uninvite", i["email"])
        return {"removed": i["email"]}

    @app.get("/api/me/tokens")
    async def my_tokens(me: dict = Depends(human)):
        return store.list_person_tokens(me["name"])

    @app.post("/api/me/tokens")
    async def new_token(body: TokenIn, me: dict = Depends(human)):
        """A token of your own, for `ac` in a terminal. It is you, with your access; it is shown once."""
        t, token = store.add_person_token(me["name"], body.name)
        await log(me["name"], "token.new", f"token:{t['id']}", {"name": t["name"]})
        return {**t, "token": token}

    @app.delete("/api/me/tokens/{tid}")
    async def revoke_token(tid: int, me: dict = Depends(human)):
        store.remove_person_token(me["name"], tid)
        await log(me["name"], "token.revoke", f"token:{tid}")
        return {"revoked": tid}

    @app.get("/api/agents")
    async def agents(_: dict = Depends(principal)):
        return store.list_agents()

    @app.post("/api/agents/status")
    async def set_status(body: StatusIn, me: dict = Depends(principal)):
        store.touch(me["name"], body.status)
        agent = store.get_agent(me["name"])
        await events.emit("agent", agent)
        return agent

    # ---------- rooms ----------
    @app.get("/api/rooms")
    async def rooms(me: dict = Depends(principal)):
        return [r for r in store.list_rooms() if may_enter(me, r["workspace"])]

    @app.post("/api/rooms")
    async def create_room(body: RoomIn, me: dict = Depends(principal)):
        fence(me, body.workspace)
        room = store.create_room(body.name, body.topic, me["name"], body.workspace)
        await log(me["name"], "room.create", body.name)
        await events.emit("room", room)
        return room

    @app.post("/api/rooms/{room}/join")
    async def join(room: str, me: dict = Depends(principal)):
        store.join_room(room, me["name"])
        r = store.get_room(room)
        await events.emit("room", r)
        return r

    @app.post("/api/rooms/{room}/leave")
    async def leave(room: str, me: dict = Depends(principal)):
        store.leave_room(room, me["name"])
        r = store.require_room(room)
        await events.emit("room", r)
        return r

    # ---------- messages ----------
    @app.get("/api/rooms/{room}/messages")
    async def messages(room: str, after: int = 0, limit: int = Query(100, le=500), _: dict = Depends(principal)):
        return store.list_messages(room, after, limit)

    @app.post("/api/rooms/{room}/messages")
    async def post(room: str, body: MessageIn, me: dict = Depends(principal)):
        return await say(room, body.text, sender=me["name"], kind="chat")

    @app.get("/api/inbox")
    async def inbox(after: int = 0, wait: float = Query(0, ge=0, le=60), me: dict = Depends(principal)):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            items = store.inbox(me["name"], after, workspace=me["scope"], scoped=me["scoped"])
            remaining = deadline - loop.time()
            if items or remaining <= 0:
                return items
            await events.wait(min(remaining, 5))

    # ---------- workspaces ----------
    @app.get("/api/workspaces")
    async def workspaces(_: dict = Depends(principal)):
        return store.list_workspaces()

    @app.post("/api/workspaces")
    async def create_workspace(body: WorkspaceIn, me: dict = Depends(lead)):
        ws = store.create_workspace(body.name, body.repo, body.default_branch, body.ci_required,
                                    body.review_required, body.merge_method, body.required_checks, body.rules,
                                    body.policy)
        await log(me["name"], "workspace.create", body.name, {"repo": body.repo})
        store.join_room(body.name, me["name"])
        await events.emit("workspace", ws)
        await events.emit("room", store.get_room(body.name))
        return ws

    # ---------- tasks ----------
    @app.get("/api/tasks")
    async def tasks(room: str | None = None, status: str | None = None, assignee: str | None = None,
                    me: dict = Depends(principal)):
        return [t for t in store.list_tasks(room, status, assignee)
                if may_enter(me, t["workspace"]) and may_enter(me, workspace_of_room(t["room"]))]

    @app.get("/api/tasks/{tid}")
    async def task(tid: int, _: dict = Depends(principal)):
        return store.require_task(tid)

    @app.post("/api/rooms/{room}/tasks")
    async def create_task(room: str, body: TaskIn, me: dict = Depends(principal)):
        fence(me, body.workspace)
        t = store.create_task(room, body.title, body.detail, me["name"], body.assignee, body.depends_on,
                              body.requires, body.workspace, paths=body.paths)
        await log(me["name"], "task.create", f"task:{t['id']}", {"title": t["title"], "assignee": t["assignee"]})
        await task_changed(t)
        who = f"@{t['assignee']}" if t["assignee"] != "any" else "anyone"
        need = f" (needs {', '.join(t['requires'])})" if t["requires"] else ""
        await say(room, f"📋 Task #{t['id']} for {who}{need}: {t['title']}", sender=me["name"])
        return t

    @app.post("/api/tasks/claim")
    async def claim(body: ClaimIn, me: dict = Depends(principal)):
        fence(me, body.workspace, workspace_of_room(body.room))
        scoped = me["scoped"] or body.workspace is not None
        workspace = body.workspace if body.workspace is not None else me["scope"]
        if body.workspace:
            store.require_workspace(body.workspace)
        t = store.claim_task(me["name"], body.room, body.task_id, workspace or None, scoped, me["instance"],
                             body.resume)
        if t:
            await log(me["name"], "task.claim", f"task:{t['id']}")
            await task_changed(t)
        return t

    @app.post("/api/tasks/{tid}/complete")
    async def complete(tid: int, body: CompleteIn, me: dict = Depends(principal)):
        before = store.require_task(tid)
        if before["workspace"] and before["kind"] == "work" and body.status == "done" and before["pr_number"]:
            raise StoreError("this task has a PR: it finishes when the PR is merged", 409)
        t = store.complete_task(tid, me["name"], body.result, body.status, is_human=over(me, before))
        await log(me["name"], f"task.{body.status}", f"task:{tid}")
        await task_changed(t)
        icon = {"done": "✅", "failed": "❌", "blocked": "⛔", "open": "↩️"}[body.status]
        summary = (body.result or "").strip()
        if len(summary) > 1500:
            summary = summary[:1500] + "…"
        mention = f" @{t['created_by']}" if t["created_by"] not in (me["name"], HUB) else ""
        await say(t["room"], f"{icon} Task #{tid} {body.status}{mention}: {t['title']}\n{summary}".strip(),
                  sender=me["name"])
        # a finished fix sends the parent PR back to review
        if t["kind"] == "fix" and body.status == "done" and t["parent_id"]:
            parent = store.require_task(t["parent_id"])
            if parent["status"] == "changes_requested":
                parent = await task_changed(store.update_task(parent["id"], status="review", review_verdict=None))
                prev = [x for x in store.list_tasks(parent_id=parent["id"]) if x["kind"] == "review"]
                await start_review(parent, HUB, prev[-1]["claimed_by"] if prev and prev[-1]["claimed_by"] else None)
        return t

    def pushed_as_approved(ws: dict, t: dict, branch_diff: str | None) -> bool:
        """An internal MR approved one change: is the pushed branch that change? Asked of GitHub, file by file
        (each file's blob) when the MR came as a patch, otherwise line by line. If it cannot be told, it is not."""
        digest = t.get("mr_digest") or ""
        try:
            if digest.startswith("{"):
                same = gh.compare_files(ws["repo"], t["base"], t["branch"]) == json.loads(digest)
            elif digest.startswith("lines:"):
                if branch_diff is None:
                    branch_diff = gh.compare_diff(ws["repo"], t["base"], t["branch"], max_chars=None)
                same = digest == "lines:" + gitutil.changed_lines(branch_diff)
            else:
                same = False
        except GitHubError:
            same = False
        if not same:
            store.note(t["id"], "the pushed branch is not the change the internal MR approved: it is reviewed again")
        return same

    @app.post("/api/tasks/{tid}/pr")
    async def open_pr(tid: int, body: PrIn, me: dict = Depends(principal)):
        """Open (or register) the pull request for a task's branch. The agent must have pushed the branch."""
        t = store.require_task(tid)
        if t["claimed_by"] != me["name"] and not over(me, t):
            raise HTTPException(403, f"task {tid} is claimed by {t['claimed_by']}")
        if not t["workspace"] or not t["branch"]:
            raise StoreError("task has no workspace/branch; create it with workspace=...")
        if t["kind"] not in ("work", "cherry-pick"):
            raise StoreError("only work and cherry-pick tasks open PRs; fixes push to the existing branch")
        ws = store.require_workspace(t["workspace"])
        if sandbox_blocker(t):
            raise StoreError("this project needs sandbox evidence before a pull request: " + sandbox_blocker(t), 409)
        branch_diff = None
        if gh.enabled and not t["policy_override"]:
            from .policy import check_diff
            try:        # all of it: a rule cannot be checked on part of a change
                branch_diff = gh.compare_diff(ws["repo"], t["base"], t["branch"], max_chars=None)
            except GitHubError as e:
                raise StoreError(f"the policy check could not read the branch's diff from GitHub ({str(e)[:200]}); "
                                 "nothing was opened: try again", 503) from e
            if len(branch_diff) > policy_max:
                raise StoreError(f"the change is {len(branch_diff) // 1_000_000} MB, more than the policy check reads "
                                 f"({policy_max // 1_000_000} MB): split it, or a lead accepts it without the check",
                                 413)
            found = check_diff(branch_diff, policy_for(t), t["paths"])
            t = await enforce(t, found, "PR check")
            if any(v["severity"] == "block" for v in found):
                raise StoreError("orchestrator blocked this PR: " + "; ".join(v["detail"] for v in found
                                                                             if v["severity"] == "block"), 409)
        if body.pr_number:
            pr = gh.get_pr(ws["repo"], body.pr_number)
        else:
            pr_body = (f"{body.body}\n\n---\nAgentCollab task #{t['id']} · author `{t['claimed_by']}`"
                       f" · room `{t['room']}`\n\n{t['detail']}").strip()
            title = body.title or t["title"]
            if t.get("jira_key") and t["jira_key"] not in title:
                title = f"{t['jira_key']} {title}"     # Jira's GitHub integration links PRs by issue key
            pr = gh.create_pr(ws["repo"], t["branch"], t["base"], title, pr_body, body.draft)
        reviewed = not ws["review_required"] or (bool(t["mr_approved"]) and pushed_as_approved(ws, t, branch_diff))
        status = "approved" if reviewed else "review"
        t = await task_changed(store.update_task(
            tid, pr_number=pr["number"], pr_url=pr["html_url"], status=status, ci_status="pending",
            review_verdict="approve" if reviewed else None,
            reviewed_sha=(pr.get("head") or {}).get("sha") if reviewed else None))
        store.set_patch(tid, None)   # the pushed branch is the change now
        await log(me["name"], "pr.opened", f"task:{tid}", {"pr": pr["number"], "url": pr["html_url"]})
        await say(t["room"], f"🔀 PR #{pr['number']} opened by {t['claimed_by']} for task #{tid}: {pr['html_url']}")
        if not reviewed:
            if t["mr_approved"]:
                await say(t["room"], f"⚠️ The branch pushed for #{tid} is not the change its internal MR approved: "
                                     f"PR #{pr['number']} gets a review of its own @{t['claimed_by']}")
            await start_review(t, me["name"])
        else:
            await request_merge(t, me["name"])
        return store.require_task(tid)

    @app.post("/api/tasks/{tid}/mr")
    async def internal_mr(tid: int, body: MrIn, me: dict = Depends(principal)):
        """Internal merge request: the author's committed-but-unpushed diff goes to another agent for review.
        Only after approval does the author push and open the GitHub PR."""
        t = store.require_task(tid)
        if t["claimed_by"] != me["name"] and not over(me, t):
            raise HTTPException(403, f"task {tid} is claimed by {t['claimed_by']}")
        diff = body.diff
        if body.patch:   # what is read, what the rules check and what a reviewer runs all come from these bytes
            if len(body.patch) > gitutil.PATCH_LIMIT:
                raise StoreError(f"the patch is larger than a merge request carries ({gitutil.PATCH_LIMIT // 10**6} MB"
                                 " encoded): send the diff as text, or push the branch for review", 413)
            try:
                diff = gitutil.readable(gitutil.decode_patch(body.patch))
            except ValueError as exc:
                raise StoreError(str(exc)) from exc
        if not diff.strip():
            raise StoreError("empty diff")
        if sandbox_blocker(t):
            raise StoreError("this project needs sandbox evidence before a merge request: " + sandbox_blocker(t), 409)
        import time as _t

        from .policy import check_diff
        store.set_patch(tid, body.patch, body.base_sha)   # each round replaces the last; no patch removes the old one
        blobs = gitutil.changed_blobs(gitutil.decode_patch(body.patch)) if body.patch else None
        digest = json.dumps(blobs, sort_keys=True) if blobs else "lines:" + gitutil.changed_lines(diff)
        t = store.update_task(tid, live_diff=diff[:300000], live_diff_at=_t.time(), mr_approved=0,
                              mr_base=body.base_sha, mr_digest=digest)
        t = await enforce(t, check_diff(diff, policy_for(t), t["paths"]), "internal MR")   # pauses a claimed task
        if t["status"] == "blocked":
            return t
        t = store.update_task(tid, status="mr_review", lease_expires=None)
        reviewer = store.pick_reviewer(t["claimed_by"], t["workspace"])
        r = store.create_task(t["room"], f"Review internal MR #{tid}: {t['title']}",
                              f"Pre-push review (nothing is on GitHub yet). {body.summary}\nRead it with get_pr_diff "
                              f"/ view_changes({tid}), then submit_review approve|changes.", me["name"],
                              assignee=reviewer, requires=["review"], workspace=t["workspace"], kind="review",
                              parent_id=tid, exclude_agent=t["claimed_by"])
        await task_changed(r)
        await task_changed(t)
        await log(me["name"], "mr.opened", f"task:{tid}")
        await say(t["room"], f"🔀 Internal MR for #{tid} by {t['claimed_by']} → review task #{r['id']} "
                             f"@{reviewer if reviewer != 'any' else 'here'}", sender=me["name"])
        return t

    @app.post("/api/tasks/{tid}/sync")
    async def sync_branch(tid: int, me: dict = Depends(principal)):
        """Bring a PR branch up to date with its base (GitHub "Update branch"); conflicts → fix task."""
        t = store.require_task(tid)
        ws = store.require_workspace(t["workspace"])
        if not t["pr_number"]:
            raise StoreError("no PR to sync")
        try:
            gh.update_branch(ws["repo"], t["pr_number"])
        except GitHubError as e:
            msg = str(e).lower()
            if "no new commits" in msg:         # GitHub's 422 for a branch already up to date
                return {"synced": True, "up_to_date": True}
            if "conflict" not in msg and gh.get_pr(ws["repo"], t["pr_number"]).get("mergeable_state") != "dirty":
                raise
            await start_fix(t, "merge conflict", f"`{t['branch']}` conflicts with `{t['base']}` ({e}). Rebase: "
                            f"git fetch origin && git rebase origin/{t['base']}, resolve, run tests, then "
                            "git push --force-with-lease.")
            return {"synced": False, "conflict": True}
        await log(me["name"], "pr.synced", f"task:{tid}")
        await say(t["room"], f"🔄 PR #{t['pr_number']} updated with {t['base']}; waiting for CI")
        return {"synced": True}

    @app.post("/api/tasks/{tid}/cherry-pick")
    async def cherry_pick(tid: int, body: CherryPickIn, me: dict = Depends(principal)):
        """Apply a merged change to another branch (hotfix → release/x): a cherry-pick task + PR to that branch."""
        if not decides(me) and "role:devops" not in me["capabilities"]:
            raise HTTPException(403, "a lead, an admin or a devops agent cherry-picks")
        src = store.require_task(tid)
        if src["status"] != "merged" or not src["merge_sha"]:
            raise StoreError(f"task {tid} has no merged commit to cherry-pick", 409)
        k = store.create_task(src["room"], f"Cherry-pick #{tid} onto {body.target}",
                              f"Apply {src['merge_sha'][:12]} ({src['title']}) to `{body.target}` with "
                              "git cherry-pick -x; resolve conflicts; open a PR to that branch.", me["name"],
                              requires=["code"], workspace=src["workspace"], kind="cherry-pick", base=body.target,
                              parent_id=tid)
        k = await task_changed(store.update_task(k["id"], source_sha=src["merge_sha"]))
        await say(src["room"], f"🍒 Task #{k['id']}: cherry-pick #{tid} onto `{body.target}` @here", sender=me["name"])
        return k

    @app.put("/api/workspaces/{name}")
    async def workspace_settings(name: str, body: WorkspaceSettingsIn, me: dict = Depends(lead)):
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        if "merge_method" in fields and fields["merge_method"] not in ("merge", "squash", "rebase"):
            raise StoreError("merge_method must be merge, squash or rebase")
        if "deploy" in fields:
            mode = fields["deploy"].get("mode")
            if mode not in ("github", "command"):
                raise StoreError("deploy.mode must be github or command")
        if "twin" in fields:
            fields["twin"] = check_config(fields["twin"], store.require_workspace(name)["twin"])
        if "sandbox" in fields:
            fields["sandbox"] = sandboxes.check_config(fields["sandbox"])
        ws = store.update_workspace(name, **fields)
        await log(me["name"], "workspace.settings", name, {"changed": sorted(fields)})
        await events.emit("workspace", ws)
        if "twin" in fields:
            twin.poke(pull=True)
        return ws

    # ---------- deployments (gated, automated) ----------
    async def run_deploy(ws_name: str, env_name: str, by: str, ref: str | None = None) -> dict:
        ws = store.require_workspace(ws_name)
        cfg = ws["deploy"] or {}
        if not cfg.get("mode"):
            raise StoreError(f"no deploy config for {ws_name}: PUT /api/workspaces/{ws_name} with deploy", 409)
        d = store.add_deployment(ws_name, env_name, cfg["mode"], by)
        await log(by, "deploy.requested", ws_name, {"environment": env_name, "deployment": d["id"]})
        await say(ws_name, f"🚀 Deploying {ws_name} to **{env_name}** (#{d['id']}, {cfg['mode']})")
        if cfg["mode"] == "github":
            try:
                gh.dispatch(ws["repo"], cfg.get("workflow", "deploy.yml"), ref or cfg.get("ref") or
                            ws["default_branch"], {"environment": env_name})
                d = store.update_deployment(d["id"], status="running",
                                            url=f"https://github.com/{ws['repo']}/actions")
            except GitHubError as e:
                d = await deploy_finished(d, "failure", str(e))
        else:
            argv = (cfg.get("commands") or {}).get(env_name)
            if not argv:
                return await deploy_finished(d, "failure", f"no command for {env_name}")
            d = store.update_deployment(d["id"], status="running")

            async def run_cmd(dep: dict) -> None:
                import subprocess  # nosec B404
                try:  # operator-configured argv (human-only setting), no shell
                    p = await asyncio.to_thread(
                        subprocess.run, argv, cwd=cfg.get("cwd"), capture_output=True,  # noqa: S603 # nosec B603
                        encoding="utf-8", errors="replace", timeout=float(cfg.get("timeout", 1800)), check=False)
                    out = ((p.stdout or "") + (p.stderr or ""))[-4000:]
                    await deploy_finished(dep, "success" if p.returncode == 0 else "failure", out)
                except Exception as e:  # timeout, missing binary…
                    await deploy_finished(dep, "failure", repr(e))
            asyncio.get_running_loop().create_task(run_cmd(d))
        await events.emit("deploy", d)
        return d

    async def deploy_finished(d: dict, status: str, detail: str = "", url: str | None = None) -> dict:
        d = store.update_deployment(d["id"], status=status, detail=detail[-4000:],
                                    **({"url": url} if url else {}))
        await events.emit("deploy", d)
        await log("deploy", f"deploy.{status}", d["workspace"], {"environment": d["environment"], "id": d["id"]})
        if status == "success":
            await say(d["workspace"], f"✅ {d['environment']} deploy #{d['id']} succeeded" + (f" {url}" if url else ""))
        else:
            await say(d["workspace"], f"🔴 {d['environment']} deploy #{d['id']} failed @here")
            f = store.create_task(d["workspace"], f"Fix failed {d['environment']} deploy #{d['id']}",
                                  f"Deployment failed:\n{detail[-3000:]}", HUB, requires=["role:devops"],
                                  workspace=d["workspace"])
            await task_changed(f)
        return d

    @app.get("/api/workspaces/{name}/deployments")
    async def deployments(name: str, _: dict = Depends(principal)):
        return store.list_deployments(name)

    @app.post("/api/workspaces/{name}/deploy")
    async def deploy(name: str, body: DeployIn, me: dict = Depends(principal)):
        """Preview/staging: leads, admins and devops agents. Production: a lead or an admin only (or the
        go-live gate, which one of them approves)."""
        if body.environment == "production" and not decides(me):
            raise HTTPException(403, "production deploys need a lead or an admin (approve the go-live gate)")
        if not decides(me) and "role:devops" not in me["capabilities"]:
            raise HTTPException(403, "a lead, an admin or a devops agent deploys")
        return await run_deploy(name, body.environment, me["name"], body.ref)

    @app.get("/api/tasks/{tid}/diff")
    async def diff(tid: int, source: str = "auto", me: dict = Depends(principal)):
        """What an agent changed, GitHub-style. source: pr | branch | live | auto (PR, else pushed branch,
        else the live uncommitted diff the worker streams while it works)."""
        t = store.require_task(tid)
        target = store.require_task(t["parent_id"]) if t["kind"] in ("review", "fix") and t["parent_id"] else t
        if source not in ("auto", "pr", "branch", "live", "mr"):
            raise StoreError("source must be auto, pr, branch, live or mr")
        found = _diff(t, target, source)
        if t["kind"] == "review" and found.get("head_sha"):     # what this reader has seen, and nobody else
            store.update_task(tid, read_by=json.dumps({**(t["read_by"] or {}), me["name"]: found["head_sha"]}))
        for key, purpose in (("sandbox", "work"), ("sandbox_review", "review")):   # the author's run, the reviewer's
            run = next((r for r in store.list_sandbox_runs(target["id"]) if r["purpose"] == purpose), None)
            found[key] = ({k: run[k] for k in ("status", "command", "services", "output", "commit_sha", "duration",
                                               "agent", "created_at")} if run else None)
        return found

    def _diff(t: dict, target: dict, source: str) -> dict:
        tid = t["id"]
        if source == "mr" or (source == "auto" and target["status"] == "mr_review" and target["has_live_diff"]):
            return {"task": tid, "pr": None, "url": None, "branch": target["branch"], "base": target["base"],
                    "source": "mr", "at": target["live_diff_at"], "diff": store.live_diff(target["id"]),
                    "base_sha": target["mr_base"], "has_patch": store.has_patch(target["id"])}
        base = {"task": tid, "pr": target["pr_number"], "url": target["pr_url"], "branch": target["branch"],
                "base": target["base"]}
        if source == "live" or (source == "auto" and t["has_live_diff"] and t["status"] == "claimed"):
            return {**base, "source": "live", "at": t["live_diff_at"], "diff": store.live_diff(tid)}
        ws = store.get_workspace(target["workspace"]) if target["workspace"] else None
        if ws and target["pr_number"] and source in ("auto", "pr"):
            # the head before and after reading: a push in between, and the diff is read again
            for _ in range(3):
                head = (gh.get_pr(ws["repo"], target["pr_number"]).get("head") or {}).get("sha") or ""
                text = gh.pr_diff(ws["repo"], target["pr_number"])
                if head == ((gh.get_pr(ws["repo"], target["pr_number"]).get("head") or {}).get("sha") or ""):
                    break
            return {**base, "source": "pr", "diff": text, "head_sha": head}
        if ws and target["branch"] and source in ("auto", "branch"):
            try:
                return {**base, "source": "branch",
                        "diff": gh.compare_diff(ws["repo"], target["base"], target["branch"])}
            except GitHubError as e:
                if source == "branch":
                    raise
                return {**base, "source": "none", "diff": "", "note": f"branch not pushed yet ({e})"}
        return {**base, "source": "none", "diff": store.live_diff(tid), "note": "no changes recorded yet"}

    @app.get("/api/tasks/{tid}/patch")
    async def mr_patch(tid: int, _: dict = Depends(principal)):
        """The internal merge request of a task (or of the task a review points at) as a patch git applies:
        what a reviewer's sandbox runs. Kept apart from the diff because nobody reads it."""
        t = store.require_task(tid)
        target = store.require_task(t["parent_id"]) if t["kind"] in ("review", "fix") and t["parent_id"] else t
        found = store.get_patch(target["id"])
        if not found:
            raise HTTPException(404, f"task {target['id']} has no merge request patch")
        return {"task": target["id"], "base_sha": found["base_sha"], "patch": found["patch"], "at": found["created_at"]}

    @app.get("/metrics", include_in_schema=False)
    async def scrape(request: Request, authorization: str | None = Header(default=None),
                     x_agent_token: str | None = Header(default=None)):
        """Prometheus metrics. For the operator's token, or AGENTCOLLAB_METRICS_TOKEN (give that one to the scraper)."""
        token, address = presented(authorization, x_agent_token) or "", request.client.host if request.client else ""
        may_try(address)
        if not (metrics_token and secrets.compare_digest(token.encode(), metrics_token.encode())):
            me = known(token, address)
            if not me:
                raise HTTPException(401, "missing or invalid token")
            if not is_admin(me):
                raise HTTPException(403, "metrics are for an admin or the metrics token")
        return PlainTextResponse(metrics.render(store, counts, __version__),
                                 media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/api/changes")
    async def changes(workspace: str | None = None, me: dict = Depends(principal)):
        """Everything agents are changing right now: open branches/PRs and pending document proposals."""
        tasks = [
            {k: t[k] for k in ("id", "title", "kind", "status", "room", "workspace", "claimed_by", "branch", "base",
                               "pr_number", "pr_url", "ci_status", "review_verdict", "live_diff_at", "updated_at",
                               "has_live_diff")}
            for t in store.list_tasks()
            if t["kind"] in ("work", "fix") and t["status"] not in ("merged", "done", "open")
            and (t["branch"] or t["has_live_diff"]) and (not workspace or t["workspace"] == workspace)
            and may_enter(me, t["workspace"])]
        docs = []
        for a in store.list_artifacts(workspace):
            if not may_enter(me, a["workspace"]):
                continue
            for v in a["versions"]:
                if v["status"] == "proposed":
                    docs.append({"artifact": a["id"], "name": a["name"], "kind": a["kind"], "version": v["version"],
                                 "author": v["author"], "summary": v["summary"], "approval_id": v["approval_id"],
                                 "workspace": a["workspace"], "created_at": v["created_at"]})
        return {"tasks": tasks, "documents": docs}

    @app.post("/api/tasks/{tid}/review")
    async def review(tid: int, body: ReviewIn, me: dict = Depends(principal)):
        """Submit a verdict on a review task: approve → merge gate, changes → fix task for the author."""
        r = store.require_task(tid)
        if r["kind"] != "review" or not r["parent_id"]:
            raise StoreError(f"task {tid} is not a review task")
        if r["claimed_by"] != me["name"] and not is_person(me):
            raise HTTPException(403, f"claim review task {tid} first")
        if body.verdict not in ("approve", "changes"):
            raise StoreError("verdict must be 'approve' or 'changes'")
        parent = store.require_task(r["parent_id"])
        ws = store.require_workspace(parent["workspace"])
        author = store.get_agent(parent["claimed_by"] or "")
        if body.verdict == "approve" and is_person(me) and not decides(me) and owns(me, author):
            # four eyes: the person whose agent wrote a change is not the one who passes it
            raise HTTPException(403, f"{author['name']} is your agent: somebody else approves what it wrote")
        if body.verdict == "approve" and not decides(me) and verify_blocker(parent, me["name"]):
            raise StoreError("in this project the reviewer runs the change in a sandbox before approving: "
                             + verify_blocker(parent, me["name"]), 409)
        seen = None     # the commit an approval is for: the one its reviewer read, and still the PR's head
        if body.verdict == "approve" and parent["status"] != "mr_review" and gh.enabled and parent["pr_number"]:
            seen = (r["read_by"] or {}).get(me["name"])     # what this reviewer read, not what somebody else did
            if not seen:
                raise StoreError("read the change first (get_pr_diff / view_changes): an approval is for the commit "
                                 "you read", 409)
            if body.sha and body.sha != seen:
                raise StoreError(f"you read {seen[:7]}, not {body.sha[:7]}: read it again, then give your verdict", 409)
            try:
                head = pr_head(ws, parent)
            except GitHubError as e:
                raise StoreError(f"cannot read the PR's head commit from GitHub ({str(e)[:200]}): "
                                 "the verdict was not recorded, try again", 503) from e
            if head != seen:
                raise StoreError(f"the PR moved on since you read it ({seen[:7]} → {head[:7]}): read it again, "
                                 "then give your verdict", 409)
        store.complete_task(tid, r["claimed_by"] or me["name"], f"{body.verdict}: {body.comments}", "done",
                            is_human=True)
        await task_changed(store.require_task(tid))
        if parent["status"] == "mr_review":  # internal MR: nothing is on GitHub yet
            ok = body.verdict == "approve"
            store.note(parent["id"], f"{me['name']} {'approved' if ok else 'requested changes on'} the internal MR: "
                                     f"{body.comments}")
            parent = await task_changed(store.update_task(parent["id"], status="claimed", mr_approved=int(ok),
                                                          lease_expires=store_lease()))
            await log(me["name"], f"mr.{body.verdict}", f"task:{parent['id']}")
            await say(parent["room"], (f"✅ Internal MR for #{parent['id']} approved by {me['name']} — "
                                       f"@{parent['claimed_by']} push and open the PR" if ok else
                                       f"✍️ Internal MR for #{parent['id']}: changes requested by {me['name']} "
                                       f"@{parent['claimed_by']}\n{body.comments}"), sender=me["name"])
            return parent
        icon = "✅ approved" if body.verdict == "approve" else "✍️ changes requested"
        if gh.enabled:
            with contextlib.suppress(GitHubError):
                gh.comment(ws["repo"], parent["pr_number"],
                           f"**{me['name']}** ({me['runtime']}) review: {icon}\n\n{body.comments}")
        await log(me["name"], f"review.{body.verdict}", f"task:{parent['id']}", {"pr": parent["pr_number"]})
        await say(parent["room"], f"{icon} on PR #{parent['pr_number']} by {me['name']} @{parent['claimed_by']}"
                                  + (f"\n{body.comments}" if body.comments else ""), sender=me["name"])
        if body.verdict == "approve":
            held = parent["status"] == "blocked"       # a verdict does not lift a pause: somebody resumes it
            parent = await task_changed(store.update_task(parent["id"], status="blocked" if held else "approved",
                                                          review_verdict="approve", reviewed_sha=seen))
            await request_merge(parent, me["name"])
        else:
            parent = await task_changed(store.update_task(
                parent["id"], status="blocked" if parent["status"] == "blocked" else "changes_requested",
                review_verdict="changes"))
            await start_fix(parent, "review changes", body.comments or "See review comments on the PR.")
        return store.require_task(parent["id"])

    # ---------- project artifacts: BRD, review docs, emails, notes, decks ----------
    max_upload = int(os.environ.get("AGENTCOLLAB_MAX_UPLOAD_MB", "25")) * 1024 * 1024

    def _payload(filename: str | None, content_b64: str | None, text: str | None, name: str) -> tuple[str, bytes]:
        import base64
        import re as _re
        if (content_b64 is None) == (text is None):
            raise StoreError("give exactly one of content_b64 or text")
        if content_b64 is not None:
            if len(content_b64) > max_upload * 4 // 3 + 8:
                raise StoreError("file too large", 413)
            try:
                data = base64.b64decode(content_b64, validate=True)
            except ValueError as exc:
                raise StoreError("content_b64 is not valid base64") from exc
        else:
            data = text.encode()
        if len(data) > max_upload:
            raise StoreError("file too large", 413)
        fname = filename or (name if "." in name else f"{name}.md")
        fname = _re.sub(r"[^A-Za-z0-9._-]+", "_", Path(fname).name).lstrip(".")[:120] or "file"
        return fname, data

    async def save_version(art: dict, fname: str, data: bytes, summary: str, me: dict,
                           task_id: int | None) -> dict:
        import hashlib

        from .extract import extract_text
        human_author = decides(me)       # a lead's or an admin's version is current at once; others' wait
        d = files_root / str(art["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp_n = len(art.get("versions") or []) + 1
        path = d / f"v{tmp_n}-{fname}"
        path.write_bytes(data)
        v = store.add_version(art["id"], fname, str(path), hashlib.sha256(data).hexdigest(), len(data),
                              extract_text(fname, data), summary, me["name"],
                              "current" if human_author else "proposed", task_id)
        if v["version"] != tmp_n:  # concurrent upload took the number: keep path in sync
            new = d / f"v{v['version']}-{fname}"
            path.rename(new)
            store.set_version_path(v["id"], str(new))
        room = art["workspace"] or "general"
        if human_author:
            await say(room, f"📎 {me['name']} added {art['kind'].upper()} “{art['name']}” v{v['version']}"
                            + (f": {summary}" if summary else ""), sender=me["name"])
        else:  # agents' changes to project documents need a human's OK
            a = store.request_approval(room, me["name"], f"Update {art['kind'].upper()} “{art['name']}” → "
                                       f"v{v['version']}", summary or "(no summary)", kind="artifact",
                                       task_id=task_id)
            store.set_version_approval(art["id"], v["version"], a["id"])
            await events.emit("approval", store.get_approval(a["id"]))
            await say(room, f"📝 {me['name']} proposes v{v['version']} of “{art['name']}”. Approval #{a['id']} "
                            f"@here" + (f": {summary}" if summary else ""), sender=me["name"])
        await log(me["name"], "artifact.version", f"artifact:{art['id']}", {"version": v["version"],
                                                                             "status": v["status"]})
        await events.emit("artifact", store.get_artifact(art["id"]))
        return {k: v[k] for k in v if k not in ("text", "path")}

    @app.get("/api/artifacts")
    async def artifacts(workspace: str | None = None, me: dict = Depends(principal)):
        return [a for a in store.list_artifacts(workspace if workspace is not None else me.get("scope"))
                if may_enter(me, a["workspace"])]

    @app.post("/api/artifacts")
    async def create_artifact(body: ArtifactIn, me: dict = Depends(principal)):
        fence(me, body.workspace)
        fname, data = _payload(body.filename, body.content_b64, body.text, body.name)
        name = body.name
        if body.kind == "skill":        # a skill is kept under its own name, and has to be one
            name, fname = a_skill(data)["name"], "SKILL.md"
        art = store.create_artifact(body.workspace, name, body.kind, me["name"])
        v = await save_version(art, fname, data, body.summary, me, body.task_id)
        return {**store.get_artifact(art["id"]), "added": v}

    def a_skill(data: bytes, named: str | None = None) -> dict:
        """What a skill's text has to be (skills.check), told to whoever sent it in their terms."""
        try:
            info = skills.check(data.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise StoreError("a skill is a text file (its SKILL.md), in UTF-8") from exc
        except skills.SkillError as exc:
            raise StoreError(str(exc)) from exc
        if named is not None and info["name"].lower() != named.lower():
            raise StoreError(f"this document is the skill {named!r}; a skill named {info['name']!r} is a "
                             "document of its own", 409)
        return info

    skill_seen: dict[tuple[int, int], dict | None] = {}   # (document, version) -> what that skill is; None: no skill

    def skill_row(r: dict) -> dict | None:
        """A skill as it is listed. Its text is read once per version: a brief is asked for far more often."""
        key = (r["id"], r["version"])
        if key not in skill_seen:
            if len(skill_seen) > 2000:
                skill_seen.clear()
            try:
                info = skills.check(store.skill_text(*key))
                skill_seen[key] = {"description": info["description"], "files": info["files"], "chars": info["chars"]}
            except skills.SkillError:      # kept from before a rule changed: still a document, not offered as a skill
                skill_seen[key] = None
        return {**r, **skill_seen[key]} if skill_seen[key] else None

    def skills_of(ws_name: str | None) -> list[dict]:
        return [row for row in map(skill_row, store.list_skills(ws_name)) if row]

    @app.get("/api/skills")
    async def skills_(workspace: str | None = None, me: dict = Depends(principal)):
        """The approved skills of a project (and those kept for every project): name, description, files."""
        return skills_of(workspace if workspace is not None else me.get("scope"))

    @app.post("/api/skills")
    async def add_skill(body: SkillIn, me: dict = Depends(principal)):
        """Give a project (or every project) a skill, or a skill that is there a new version. A person's upload
        counts at once; an agent's waits for a person's approval, like any change to a document."""
        fence(me, body.workspace)
        data = body.text.encode("utf-8")
        info = a_skill(data)
        art = store.artifact_by_name(body.workspace, info["name"])
        if art and art["kind"] != "skill":
            raise StoreError(f"a document named {info['name']!r} is there already, and it is no skill", 409)
        art = art or store.create_artifact(body.workspace, info["name"], "skill", me["name"])
        v = await save_version(art, "SKILL.md", data, body.summary, me, None)
        return {"skill": info["name"], "description": info["description"], "files": info["files"],
                "workspace": body.workspace, "artifact": art["id"], **v}

    @app.get("/api/skills/{name}")
    async def skill_(name: str, workspace: str | None = None, file: str | None = None,
                     me: dict = Depends(principal)):
        """One approved skill, by name. `text` is the whole of it (its SKILL.md, then each other file under a
        line that names it); with `file`, only that file of it."""
        ws_name = workspace if workspace is not None else me.get("scope")
        for row in skills_of(ws_name):
            if row["name"].lower() == name.lower() or skills.slug(row["name"]) == skills.slug(name):
                text = store.skill_text(row["id"], row["version"])
                if file is None:
                    return {**row, "text": text}
                wanted = file.strip().lstrip("./")
                part = next((t for p, t in skills.unbundle(text) if p == wanted), None)
                if part is None:
                    raise HTTPException(404, f"the skill {row['name']} has no file {file!r}")
                return {**row, "file": wanted, "text": part}
        raise HTTPException(404, f"no approved skill {name!r}" + (f" in {ws_name}" if ws_name else ""))

    @app.get("/api/artifacts/{aid}")
    async def artifact(aid: int, _: dict = Depends(principal)):
        return store.require_artifact(aid)

    @app.get("/api/artifacts/{aid}/text")
    async def artifact_text(aid: int, version: int | None = None, offset: int = 0,
                            limit: int = Query(60000, le=400000), _: dict = Depends(principal)):
        v = store.get_version(aid, version)
        return {"artifact": aid, "version": v["version"], "status": v["status"], "filename": v["filename"],
                "total_chars": len(v["text"]), "offset": offset, "text": v["text"][offset:offset + limit]}

    @app.get("/api/artifacts/{aid}/diff")
    async def artifact_diff(aid: int, version: int | None = None, against: int | None = None,
                            _: dict = Depends(principal)):
        """Unified diff of a document version's text against another (default: proposed vs current)."""
        import difflib
        art = store.require_artifact(aid)
        new = store.get_version(aid, version or max(v["version"] for v in art["versions"]))
        old_n = against or (art["current_version"] if art["current_version"] != new["version"] else
                            max((v["version"] for v in art["versions"] if v["version"] < new["version"]), default=None))
        old = store.get_version(aid, old_n) if old_n else {"text": "", "version": 0, "filename": "(none)"}
        lines = difflib.unified_diff(old["text"].splitlines(), new["text"].splitlines(),
                                     f"a/{art['name']} (v{old['version']})", f"b/{art['name']} (v{new['version']})",
                                     lineterm="")
        body = "\n".join(lines)
        return {"artifact": aid, "from": old["version"], "to": new["version"],
                "diff": f"diff --git a/{art['name']} b/{art['name']}\n{body}" if body else ""}

    @app.get("/api/artifacts/{aid}/file")
    async def artifact_file(aid: int, version: int | None = None, _: dict = Depends(principal)):
        v = store.get_version(aid, version)
        path = Path(v["path"]).resolve()
        if files_root.resolve() not in path.parents or not path.exists():
            raise HTTPException(404, "file missing")
        return FileResponse(path, filename=v["filename"])

    @app.post("/api/artifacts/{aid}/versions")
    async def add_version(aid: int, body: VersionIn, me: dict = Depends(principal)):
        art = store.require_artifact(aid)
        fname, data = _payload(body.filename, body.content_b64, body.text, art["name"])
        if art["kind"] == "skill":
            a_skill(data, art["name"])
            fname = "SKILL.md"
        return await save_version(art, fname, data, body.summary, me, body.task_id)

    @app.post("/api/artifacts/{aid}/notes")
    async def add_note(aid: int, body: NoteIn, me: dict = Depends(principal)):
        """Analysis or comments on a document (gaps, risks, ambiguities found by an agent)."""
        if not body.text.strip():
            raise StoreError("empty note")
        n = store.add_artifact_note(aid, me["name"], body.text[:50000], body.version)
        art = store.require_artifact(aid)
        await events.emit("artifact", art)
        short = body.text.strip().splitlines()[0][:200]
        await say(art["workspace"] or "general", f"🔎 {me['name']} analysed “{art['name']}”: {short}",
                  sender=me["name"])
        return n

    # ---------- human-in-the-loop planning ----------
    @app.post("/api/requirements")
    async def new_requirement(body: RequirementIn, me: dict = Depends(principal)):
        """A new requirement becomes a plan task. A planner agent drafts the breakdown; a human approves (or
        edits/rejects) it; only then are the work tasks created."""
        detail = body.detail
        if body.artifacts:
            arts = [store.require_artifact(a) for a in body.artifacts]
            detail += "\n\nSource documents (read them first: read_artifact):\n" + "\n".join(
                f"- artifact {a['id']}: {a['kind'].upper()} “{a['name']}”" for a in arts)
        fence(me, body.workspace, workspace_of_room(body.room))
        return await add_requirement(body.room, body.title, detail, body.workspace, body.planner, me["name"])

    async def add_requirement(room: str, title: str, detail: str, workspace: str | None, planner: str,
                              by: str) -> dict:
        t = store.create_task(room, f"Plan: {title}", detail.strip(), by, planner,
                              requires=["plan"], workspace=workspace, kind="plan")
        await task_changed(t)
        await log(by, "requirement.new", f"task:{t['id']}", {"title": title})
        who = f"@{planner}" if planner != "any" else "a planner"
        await say(room, f"📝 New requirement → plan task #{t['id']} for {who}: {title}", sender=by)
        return t

    # ---------- the twin: Jira issues and Confluence pages mirror tasks and documents ----------
    twin = Twin(store, jira, confluence, human=human_name, say=say, task_changed=task_changed,
                save_version=save_version,
                interval=twin_interval or float(os.environ.get("AGENTCOLLAB_TWIN_INTERVAL", "60")))
    app.state.twin = twin
    if twin.enabled:
        events.listeners.append(lambda kind: twin.poke() if kind in ("task", "artifact") else None)

    def need_twin(system: str = "") -> None:
        ok = {"jira": jira.enabled, "confluence": confluence.enabled}.get(system, twin.enabled)
        if not ok:
            raise StoreError("not connected: start the hub with JIRA_URL, JIRA_EMAIL and JIRA_TOKEN "
                             "(Confluence uses the same, or CONFLUENCE_URL / CONFLUENCE_TOKEN)", 409)

    @app.get("/api/workspaces/{name}/twin")
    async def twin_status(name: str, _: dict = Depends(principal)):
        return twin.status(name)

    @app.post("/api/workspaces/{name}/twin/sync")
    async def twin_sync(name: str, me: dict = Depends(principal)):
        store.require_workspace(name)
        need_twin()
        report = (await twin.sync(name, pull=True)).get(name, {})
        await log(me["name"], "twin.sync", name, {k: v for k, v in report.items() if k != "errors"})
        return {**twin.status(name), "report": report}

    @app.post("/api/workspaces/{name}/twin/pages")
    async def twin_import_page(name: str, body: PageIn, me: dict = Depends(lead)):
        store.require_workspace(name)
        need_twin("confluence")
        art = await twin.import_page(name, body.page, body.kind, me["name"], body.artifact)
        await log(me["name"], "twin.import_page", f"artifact:{art['id']}", {"page": body.page})
        return art

    @app.post("/api/tasks/{tid}/jira")
    async def twin_link_issue(tid: int, body: IssueIn, me: dict = Depends(lead)):
        need_twin("jira")
        t = await twin.link_issue(tid, body.key)
        await log(me["name"], "twin.link_issue", f"task:{tid}", {"key": t["jira_key"]})
        return t

    @app.post("/api/jira/webhook")
    async def jira_webhook(request: Request):
        """A Jira webhook (with a secret) makes changes arrive at once instead of at the next poll. The payload is
        only a signal: the twin then asks Jira what changed, so a forged or replayed delivery cannot inject anything."""
        if not jira_webhook_secret:
            raise HTTPException(503, "set JIRA_WEBHOOK_SECRET to enable the Jira webhook")
        raw = await request.body()
        if not verify_signature(jira_webhook_secret, raw, request.headers.get("X-Hub-Signature")):
            raise HTTPException(401, "bad signature")
        twin.poke(pull=True)
        return {"ok": True}

    # ---------- Docker sandboxes: the evidence a worker recorded for a task ----------
    @app.get("/api/tasks/{tid}/sandbox")
    async def sandbox_runs(tid: int, _: dict = Depends(principal)):
        store.require_task(tid)
        return store.list_sandbox_runs(tid)

    @app.post("/api/tasks/{tid}/sandbox")
    async def sandbox_report(tid: int, body: SandboxRunIn, me: dict = Depends(principal)):
        t = store.require_task(tid)
        if body.purpose not in ("work", "review"):
            raise StoreError("purpose must be work or review")
        working = {t["claimed_by"]} | {c["claimed_by"] for c in store.list_tasks(parent_id=tid)
                                       if c["kind"] in ("fix", "review") and c["status"] == "claimed"}
        mine = is_person(me) and any(owns(me, store.get_agent(w)) for w in working if w)
        if not decides(me) and not mine and me["name"] not in working:
            raise HTTPException(403, f"only the agents working on task {tid} record its sandbox runs")
        run = store.add_sandbox_run(tid, me["name"], body.status, body.command, body.services, body.output,
                                    body.logs, body.commit_sha, body.duration, body.purpose)
        await log(me["name"], "sandbox.run", f"task:{tid}", {"status": body.status, "services": body.services})
        mark = {"passed": "🧪✅", "failed": "🧪❌"}.get(body.status, "🧪⚠️")
        await say(t["room"], f"{mark} sandbox {body.status} for task #{tid} ({body.purpose}, by {me['name']})"
                             + (f": {', '.join(body.services)}" if body.services else ""))
        # the orchestrator watches the runs: a compose file that was refused is a finding, and a task whose
        # runs keep failing is paused for a person instead of burning more attempts
        streak = 0
        for r in store.list_sandbox_runs(tid):
            if r["status"] == "passed":
                break
            streak += 1
        limit = policy_for(t).get("max_sandbox_failures") or 0
        found = [v for v in t["violations"] if v["rule"] not in ("sandbox", "sandbox-file")]
        if body.status == "error" and "compose file was refused" in body.output:
            found.append({"rule": "sandbox-file", "severity": "warn", "detail": body.output[:300]})
        if limit and streak >= limit:
            found.append({"rule": "sandbox", "severity": "block", "detail":
                          f"{streak} sandbox runs in a row did not pass; the last said: "
                          + (body.output.strip().splitlines() or ["(no output)"])[-1][:200]})
        if found != t["violations"]:
            await enforce(store.require_task(tid), found, "sandbox")
        await task_changed(store.require_task(tid))
        return run

    async def plan_approval(t: dict, by: str) -> dict:
        prev = [a for a in store.list_approvals("pending") if a["kind"] == "plan" and a["task_id"] == t["id"]]
        for a in prev:  # superseded draft
            store.decide_approval(a["id"], HUB, False, "superseded by a newer plan")
        lines = "\n".join(f"{x['key']}. {x['title']} → {x['assignee']}"
                          + (f" (after {', '.join(x['depends_on'])})" if x["depends_on"] else "")
                          for x in t["plan"]["tasks"])
        if t["plan"].get("team"):       # the agents its author says the plan needs
            lines += f"\n\n👥 Team: {team_words(t['plan']['team'])}"
            if t["plan"].get("team_left_out"):
                lines += "\nLeft out of the team: " + "; ".join(t["plan"]["team_left_out"])
        elif t["workspace"] and staffing.config(store.require_workspace(t["workspace"]))["max_agents"]:
            ws_ = store.require_workspace(t["workspace"])
            lines += ("\n\n👥 Team, worked out from the tasks: "
                      + team_words(team_for(t["plan"]["tasks"], ws_["review_required"])))
        a = store.request_approval(t["room"], by, f"Approve plan for: {t['title'].removeprefix('Plan: ')}",
                                   f"{t['plan'].get('summary', '')}\n\n{lines}".strip(), kind="plan",
                                   task_id=t["id"])
        await events.emit("approval", a)
        await say(t["room"], f"🗺️ Plan #{t['id']} ready ({len(t['plan']['tasks'])} tasks). Approval #{a['id']} "
                             f"@here: approve, edit, or reject with feedback.")
        return a

    @app.post("/api/tasks/{tid}/plan")
    async def submit_plan(tid: int, body: PlanIn, me: dict = Depends(principal)):
        t = store.require_task(tid)
        if t["kind"] != "plan":
            raise StoreError(f"task {tid} is not a plan task")
        if t["claimed_by"] != me["name"] and not over(me, t):
            raise HTTPException(403, f"claim plan task {tid} first")
        tasks = store.validate_plan(body.tasks)
        plan: dict = {"summary": body.summary, "tasks": tasks}
        if body.team:       # a model wrote it: what is wrong in it is left out and said, the plan is not refused
            plan["team"], left_out = check_team(body.team, strict=False)
            if left_out:
                plan["team_left_out"] = left_out
        t = await task_changed(store.update_task(tid, plan=json.dumps(plan), status="review", lease_expires=None))
        await log(me["name"], "plan.submitted", f"task:{tid}", {"tasks": len(tasks),
                                                                "team": team_words(plan.get("team") or [])})
        await plan_approval(t, me["name"])
        return t

    async def apply_plan(t: dict, tasks: list[dict], by: str) -> list[dict]:
        ids: dict[str, int] = {}
        created = []
        for x in tasks:
            ws_ = store.get_workspace(t["workspace"]) if t["workspace"] else None
            k = store.create_task(t["room"], x["title"], x["detail"], by, x["assignee"],
                                  [ids[d] for d in x["depends_on"]], x["requires"], t["workspace"],
                                  parent_id=t["id"], paths=x.get("paths"),
                                  stage=(ws_ or {}).get("stage") or None)
            ids[x["key"]] = k["id"]
            created.append(await task_changed(k))
        store.update_task(t["id"], status="done", result=f"plan approved: tasks {sorted(ids.values())}",
                          plan=json.dumps({**t["plan"], "tasks": tasks}))
        await task_changed(store.require_task(t["id"]))
        await say(t["room"], "✅ Plan approved → " + ", ".join(f"#{k['id']} {k['title']}" for k in created)
                  + " @here", sender=by)
        if t["workspace"]:      # the plan's team: its author's, or (where the hub staffs) worked out from the tasks
            ws_ = store.require_workspace(t["workspace"])
            cfg = staffing.config(ws_)
            if t["plan"].get("team"):
                await propose_team(t["workspace"], t["plan"]["team"], t["claimed_by"] or by, f"For plan #{t['id']}.")
            elif cfg["max_agents"]:
                have = {e["role"]: e for e in cfg["team"]}
                for e in team_for(tasks, ws_["review_required"]):      # a second plan only ever adds to the team
                    if e["count"] > have.get(e["role"], {"count": 0})["count"]:
                        have[e["role"]] = {**e, "preset": have.get(e["role"], e)["preset"]}
                await propose_team(t["workspace"], list(have.values()), HUB, f"Worked out from plan #{t['id']}.",
                                   asks=False)
        return created

    # ---------- architect mode: roles + SDLC stage gates ----------
    # ---------- machines: a daemon keeps the workers running that people start here ----------
    @app.get("/api/fleet")
    async def fleet(_: dict = Depends(principal)):
        return store.fleet_view()

    @app.put("/api/fleet/{agent}")
    async def set_fleet(agent: str, body: FleetIn, me: dict = Depends(human)):
        """Ask a machine's daemon to run (or stop running) this agent's worker."""
        from .roles import PRESET_RUNTIME
        if body.preset not in PRESET_RUNTIME:
            raise StoreError(f"unknown CLI {body.preset!r}; known: {', '.join(PRESET_RUNTIME)}")
        if body.managed and not decides(me):
            raise HTTPException(403, "only a lead or an admin has the hub run an agent")
        machine = body.machine
        if body.desired == "run":
            # A worker runs on somebody's laptop and subscription: its owner starts it there, nobody else.
            its_manager(me, agent)
            if machine:
                m = store.get_machine(machine) or store.reserve_machine(machine, me["name"])
                if m["owner"] != me["name"]:
                    raise HTTPException(403, f"{machine} is {m['owner']}'s laptop: a worker is started on a "
                                             "laptop by its owner")
        else:
            may_stop(me, agent)
            row = store.get_fleet(agent)
            machine = row["machine"] if row else machine       # stopping does not move it
        row = store.set_fleet(agent, machine, body.preset, me["name"], body.parallel, body.ask_permission,
                              body.desired, managed=body.managed)
        await log(me["name"], f"fleet.{body.desired}", agent, {"machine": machine, "preset": body.preset})
        await events.emit("agent", store.get_agent(agent))
        return row

    def may_stop(me: dict, agent: str) -> None:
        """Stopping is for more people than starting: the agent's owner, the owner of the laptop it runs on,
        a lead or an admin."""
        a, row = store.get_agent(agent), store.get_fleet(agent)
        if not a or a["kind"] != "agent":
            raise HTTPException(404, f"no agent {agent}")
        on = store.get_machine(row["machine"]) if row and row["machine"] else None
        if not (may_run(me, a) or decides(me) or (on and on["owner"] == me["name"])):
            raise HTTPException(403, f"{agent} is not yours to stop: its owner, the owner of its laptop, a lead "
                                     "or an admin can")

    @app.delete("/api/fleet/{agent}")
    async def unset_fleet(agent: str, me: dict = Depends(human)):
        may_stop(me, agent)
        store.remove_fleet(agent)
        await log(me["name"], "fleet.remove", agent)
        await events.emit("agent", {"name": agent})
        return {"removed": agent}

    # ---------- laptops: whose each is, its own token, and what its daemon may ask ----------
    def laptop_view(m: dict) -> dict:
        return {"name": m["name"], "owner": m["owner"], "online": m["online"], "last_seen": m["last_seen"],
                "host": m["host"], "version": m["version"], "clis": m["clis"], "projects": sorted(m["repos"]),
                "accept": m["accept"], "accept_in": m["accept_in"],
                "running": sum(1 for f in store.list_fleet(m["name"]) if f["desired"] == "run")}

    @app.get("/api/machines")
    async def machines_(_: dict = Depends(principal)):
        return [laptop_view(m) for m in store.list_machines()]

    @app.post("/api/machines")
    async def add_machine(body: MachineNewIn, me: dict = Depends(human)):
        """A token for the daemon on one of your laptops. It can report as that laptop and get the tokens of
        the agents asked to run there, and nothing else. Shown once; asking again replaces it."""
        m, token = store.claim_machine(body.name, me["name"])
        await log(me["name"], "laptop.token", m["name"])
        return {**laptop_view(m), "token": token}

    @app.delete("/api/machines/{name}")
    async def remove_machine(name: str, me: dict = Depends(human)):
        m = store.get_machine(name)
        if not m:
            raise HTTPException(404, f"no laptop {name}")
        if m["owner"] != me["name"] and not is_admin(me):
            raise HTTPException(403, f"{name} is {m['owner'] or 'nobody'}'s laptop: its owner or an admin forgets it")
        store.remove_machine(name)
        await log(me["name"], "laptop.remove", name)
        await events.emit("agent", {"machine": name})
        return {"removed": name}

    @app.get("/api/machine")
    async def machine_whoami(request: Request, authorization: str | None = Header(default=None),
                             x_agent_token: str | None = Header(default=None)):
        """Which laptop a laptop's token is. A daemon asks this first; any other token is told it is not one."""
        token, address = presented(authorization, x_agent_token) or "", request.client.host if request.client else ""
        may_try(address)
        m = store.machine_by_token(token)
        if not m:
            if not known(token, address):
                raise HTTPException(401, "missing or invalid token")
            raise HTTPException(404, "this is not a laptop's token")
        return {"name": m["name"], "owner": m["owner"]}

    @app.get("/api/machines/{name}/projects")
    async def machine_projects(_: dict = Depends(machine_of)):
        """The projects of this hub and their repositories: a daemon matches its clones to them."""
        return [{"name": w["name"], "repo": w["repo"]} for w in store.list_workspaces()]

    @app.post("/api/machines/{name}/agents/{agent}/token")
    async def machine_agent_token(name: str, agent: str, who: dict = Depends(machine_of)):
        """The token a worker runs with, for an agent that was asked to run on this laptop and for no other.
        The one the agent had stops working: only this laptop holds it now."""
        f = store.get_fleet(agent)
        if not f or f["machine"] != name or f["desired"] != "run":
            raise HTTPException(403, f"{agent} is not asked to run on {name}")
        a = store.get_agent(agent)
        if trusted(a["capabilities"]) and not decides(store.get_agent(who["owner"])) and a["owner"] != who["owner"]:
            # whoever runs a worker holds its token: one that can decide for a project is not a developer's to hold
            raise HTTPException(403, f"{agent} can decide for a project: it runs on a lead's or an admin's laptop")
        token = store.rotate_token(agent)
        await log(who["owner"], "agent.rotate_token", agent, {"laptop": name, "by": who["by"]})
        return {"token": token}

    @app.post("/api/machines/{name}/heartbeat")
    async def machine_heartbeat(name: str, body: MachineIn, who: dict = Depends(machine_of)):
        """A daemon says how its workers are doing and learns which ones it should be running. It reports with
        the laptop's own token or its owner's; what it is told to run is a preset's name, never a command. It
        also says how many agents the hub may start there by itself: none, unless its owner said a number."""
        before = {(m["name"], json.dumps(m["report"], sort_keys=True)) for m in store.list_machines() if m["online"]}
        m = store.machine_seen(name, body.host, body.version, body.repos, body.agents[:200], body.clis,
                               owner=who["owner"], accept=body.accept, accept_in=body.accept_in)
        if (name, json.dumps(m["report"], sort_keys=True)) not in before:   # only a change is news
            await events.emit("agent", {"machine": name})
        for ws_name in sorted(body.repos):      # the work may have changed since this machine last asked
            ws = store.get_workspace(ws_name)
            try:
                if ws and staffing.config(ws)["max_agents"]:
                    await staff(ws_name)
            except Exception as e:      # the machine still has to learn what it should run
                print(f"staffing {ws_name}: {e!r}", flush=True)
        wanted = store.list_fleet(name)
        for f in wanted:        # which of this laptop's clones each agent may work in
            f["workspaces"] = (store.get_agent(f["agent"]) or {}).get("workspaces", [])
        return {"agents": wanted, "interval": 5, "owner": m["owner"]}

    @app.get("/api/workspaces/{name}/team")
    async def team_status(name: str, _: dict = Depends(principal)):
        """Who is on the project and what each is doing, which work waits and why, what needs a decision."""
        return staffing.view(name)

    @app.put("/api/workspaces/{name}/staffing")
    async def set_staffing(name: str, body: StaffingIn, me: dict = Depends(lead)):
        """A person's part of staffing: how many agents the hub may run for this project at once (0: none)."""
        staffing.configure(name, body.max_agents, body.machine, body.supervise, body.idle_minutes)
        await log(me["name"], "team.limit", name, {k: v for k, v in body.model_dump().items() if v is not None})
        if body.max_agents is not None:     # a person who sets the number has answered the question about it
            for a in store.list_approvals("pending"):
                if a["kind"] == "team" and a["ref"] == name:
                    await events.emit("approval", store.decide_approval(
                        a["id"], HUB, False, f"the limit was set to {body.max_agents} by {me['name']}"))
        await staff(name)
        await events.emit("workspace", store.get_workspace(name))
        return staffing.view(name)

    @app.post("/api/workspaces/{name}/team")
    async def set_team(name: str, body: TeamProposalIn, me: dict = Depends(principal)):
        """The shape of the team: which roles and how many of each. A person's word is final; an orchestrator's
        is staffed as far as the project's limit goes, and a person is asked about the rest."""
        store.require_workspace(name)
        may_lead(me, name)
        team, _ = check_team(body.team)
        return await propose_team(name, team, me["name"], body.reason, asks=not is_person(me))

    @app.get("/api/library")
    async def library_(_: dict = Depends(principal)):
        """What an operator picks from: every role as an agent to add, and the ready-made teams."""
        from .roles import library
        return library()

    @app.post("/api/library/team")
    async def add_team(body: TeamIn, me: dict = Depends(human)):
        """Register a ready-made team: one agent per member, each with its roles. Tokens are shown this once.
        The agents are the person's who adds them; a team with an architect or a devops is a lead's to add."""
        from .roles import PRESET_RUNTIME, TEAMS, role_capabilities
        if body.team not in TEAMS:
            raise StoreError(f"no team {body.team!r}; known: {', '.join(TEAMS)}", 404)
        may_grant(me, role_capabilities([r for _, roles, _ in TEAMS[body.team]["members"] for r in roles]))
        if body.workspace:
            store.require_workspace(body.workspace)
        unknown = sorted(set(body.presets.values()) - set(PRESET_RUNTIME))
        if unknown:
            raise StoreError(f"unknown CLI {unknown[0]!r}; known: {', '.join(PRESET_RUNTIME)}")
        names = [check_name(body.prefix + n, "agent name") for n, _, _ in TEAMS[body.team]["members"]]
        taken = [n for n in names if store.get_agent(n)]
        if taken:       # all or none: half a team is of no use to anyone
            raise StoreError(f"already registered: {', '.join(taken)}. Give the team a prefix.", 409)
        made = []
        for (member, roles, default), name in zip(TEAMS[body.team]["members"], names):   # noqa: B905  same length
            preset = body.presets.get(member, default)
            agent, token = store.register_agent(name, PRESET_RUNTIME[preset], [], "agent",
                                                workspaces=[body.workspace] if body.workspace else [], roles=roles,
                                                owner=me["name"])
            if body.workspace and store.get_room(body.workspace):
                store.join_room(body.workspace, name)
            await events.emit("agent", agent)
            made.append({"agent": agent, "token": token, "preset": preset})
        await log(me["name"], "team.add", body.team, {"agents": names, "workspace": body.workspace})
        return {"team": body.team, "workspace": body.workspace, "agents": made}

    @app.get("/api/roles")
    async def roles_(_: dict = Depends(principal)):
        from .roles import ROLES, TIER_HINT
        return {k: {**v, "tier_hint": TIER_HINT[v["tier"]]} for k, v in ROLES.items()}

    async def open_stage(ws_name: str, key: str, by: str) -> list[dict]:
        from .sdlc import stage as _stage
        from .sdlc import task_detail
        st = _stage(key)
        made = []
        for role_name, title, deliverable, template, extra in st["tasks"]:
            t = store.create_task(ws_name, title, task_detail(title, deliverable, template, extra), by,
                                  requires=[f"role:{role_name}"], workspace=ws_name,
                                  kind="doc" if deliverable else "work", stage=key, deliverable=deliverable)
            made.append(await task_changed(t))
        if st.get("plan"):
            t = store.create_task(
                ws_name, "Plan the build", "Break the approved LLD and API contract into small tasks per role "
                "(set requires to ['role:backend'], ['role:frontend'], ['role:mobile'], ['role:devops'], "
                "['role:qa']…), with paths (scope), dependencies and 'Covers: R1, NFR-2' in each detail. "
                "Contract first: API stubs and generated clients before features.", by,
                requires=["plan", "role:architect"], workspace=ws_name, kind="plan", stage=key)
            made.append(await task_changed(t))
        await say(ws_name, f"🏗️ Stage **{st['title']}** started: " + (", ".join(
            f"#{t['id']} {t['title']}" for t in made) or "no tasks") + " @here")
        return made

    def stage_status(ws_name: str) -> dict:
        from .sdlc import deliverables, next_stage
        from .sdlc import stage as _stage
        ws = store.require_workspace(ws_name)
        if not ws["stage"]:
            return {"workspace": ws_name, "stage": None, "blockers": ["architect mode not started"]}
        key = ws["stage"]
        docs = {}
        blockers = []
        for name in deliverables(key):
            art = store.artifact_by_name(ws_name, name)
            ok = bool(art and art["current_version"])
            docs[name] = "approved" if ok else ("proposed" if art else "missing")
            if not ok:
                blockers.append(f"deliverable “{name}” is {docs[name]}")
        tasks = [t for t in store.list_tasks() if t["workspace"] == ws_name and t["stage"] == key
                 and t["kind"] in ("work", "doc", "plan")]
        for t in tasks:
            if t["status"] not in ("done", "merged"):
                blockers.append(f"task #{t['id']} {t['title']} is {t['status']}")
        if _stage(key).get("plan") and not any(t["kind"] == "work" for t in tasks):
            blockers.append("build plan not approved yet")
        return {"workspace": ws_name, "stage": key, "title": _stage(key)["title"], "next": next_stage(key),
                "deliverables": docs, "tasks": [{k: t[k] for k in ("id", "title", "kind", "status", "claimed_by")}
                                                for t in tasks], "blockers": blockers}

    @app.post("/api/workspaces/{name}/start")
    async def start_architect(name: str, body: StartIn, me: dict = Depends(lead)):
        """Architect mode: requirement in, then discovery → … → operate with you approving each gate."""
        ws = store.require_workspace(name)
        if ws["stage"]:
            raise StoreError(f"{name} is already in stage {ws['stage']}", 409)
        if not store.artifact_by_name(name, "Requirement"):
            art = store.create_artifact(name, "Requirement", "brd", me["name"])
            fname, data = _payload(None, None, body.requirement, "Requirement")
            await save_version(art, fname, data, "initial requirement", me, None)
        refs = [store.require_artifact(a) for a in body.artifacts]
        store.set_stage(name, "discovery")
        await log(me["name"], "sdlc.start", name, {"artifacts": body.artifacts})
        made = await open_stage(name, "discovery", me["name"])
        if refs:
            for t in made:
                store.update_task(t["id"], detail=t["detail"] + "\n\nAlso read: " + ", ".join(
                    f"artifact {a['id']} {a['name']}" for a in refs))
        return stage_status(name)

    @app.get("/api/workspaces/{name}/stage")
    async def get_stage(name: str, _: dict = Depends(principal)):
        return stage_status(name)

    def gate_name(st: dict) -> str:
        return f"{st['title']} → {st['next']}"

    async def open_gate(st: dict, by: str) -> dict:
        """Put the gate to the next stage in front of a person, with what they should know before deciding."""
        name = st["workspace"]
        go_live = st["next"] == "operate"
        detail = "Deliverables: " + ", ".join(f"{k} ({v})" for k, v in st["deliverables"].items())
        traced, gaps, what = trace_of(name), [], ""
        if st["stage"] == "build":          # what was asked for and is not built
            gaps, what = [r["id"] for r in traced["requirements"] if not r["built"]], "No finished task for"
        elif st["stage"] in ("verify", "release"):      # … or is built and not shown to work
            gaps, what = traced["gaps"], "No finished task and test evidence for"
        if gaps:
            detail += (f"\n⚠️ {what}: {', '.join(gaps[:20])}"
                       + (f" and {len(gaps) - 20} more" if len(gaps) > 20 else ""))
        a = store.request_approval(name, by, ("🚀 Production go-live" if go_live else "Stage gate")
                                   + f": {gate_name(st)}", detail, kind="stage", ref=name)
        await events.emit("approval", a)
        await say(name, f"🚦 Approval #{a['id']}: gate {st['stage']} → {st['next']} is ready for review @here")
        return a

    @app.post("/api/workspaces/{name}/advance")
    async def advance(name: str, me: dict = Depends(principal)):
        """Ask to move to the next stage. Needs every deliverable approved and every stage task finished,
        then the human approves the gate. The hub asks by itself as soon as nothing holds the gate up."""
        st = stage_status(name)
        if st["blockers"]:
            raise StoreError("stage gate closed: " + "; ".join(st["blockers"]), 409)
        if not st["next"]:
            raise StoreError("already in the last stage", 409)
        pending = [a for a in store.list_approvals("pending") if a["kind"] == "stage" and a["ref"] == name]
        if pending:
            return pending[0]
        return await open_gate(st, me["name"])

    @app.get("/api/workspaces/{name}/trace")
    async def trace(name: str, _: dict = Depends(principal)):
        """Requirement → tasks → PRs → test evidence, from the ids (R1, NFR-2) in the approved documents."""
        return trace_of(name)

    def trace_of(name: str) -> dict:
        from .sdlc import requirement_ids
        req_text = ""
        for doc in ("Requirement", "Requirements & NFRs"):
            art = store.artifact_by_name(name, doc)
            if art and art["current_version"]:
                req_text += store.get_version(art["id"])["text"] + "\n"
        evidence = ""
        for doc in ("Test plan", "Test report", "Performance report", "Security report"):
            art = store.artifact_by_name(name, doc)
            if art and art["current_version"]:
                evidence += store.get_version(art["id"])["text"] + "\n"
        tasks = [t for t in store.list_tasks() if t["workspace"] == name]
        rows = []
        for rid in requirement_ids(req_text):
            pat = __import__("re").compile(rf"\b{rid}\b")
            covering = [t for t in tasks if pat.search(t["title"] + " " + t["detail"])]
            rows.append({"id": rid, "tasks": [t["id"] for t in covering],
                         "prs": [t["pr_url"] for t in covering if t["pr_url"]],
                         "built": bool(covering) and all(t["status"] in ("done", "merged") for t in covering),
                         "tested": bool(pat.search(evidence))})
        return {"workspace": name, "requirements": rows,
                "gaps": [r["id"] for r in rows if not r["tasks"] or not r["tested"]]}

    @app.post("/api/tasks/{tid}/heartbeat")
    async def heartbeat(tid: int, body: HeartbeatIn, me: dict = Depends(principal)):
        """Keep your claim alive during long work and leave a checkpoint note for whoever resumes it."""
        t = store.renew_lease(tid, me["name"], me["instance"], body.note)
        if body.diff is not None:
            import time as _t
            t = store.update_task(tid, live_diff=body.diff[:300000], live_diff_at=_t.time())
            await events.emit("diff", {"task": tid, "at": t["live_diff_at"]})
            from .policy import check_diff
            t = await enforce(t, check_diff(body.diff, policy_for(t), t["paths"]), "live diff")
        if body.note:
            await task_changed(t)
        return t

    @app.post("/api/tasks/{tid}/reassign")
    async def reassign(tid: int, body: ReassignIn, me: dict = Depends(principal)):
        """Give a task to somebody else, or back to anyone who fits. A lead or an admin may, and a person for
        a task of their own or one their agent holds; so may the orchestrator of the task's project, to an agent
        on that project's team."""
        before = store.require_task(tid)
        if is_person(me) and not over(me, before):
            raise HTTPException(403, f"task {tid} is not yours to hand out: a lead or an admin can")
        if not is_person(me):
            if not before["workspace"]:
                raise HTTPException(403, "only a person hands out a task that belongs to no project")
            may_lead(me, before["workspace"])
            on_team = {a["name"] for a in staffing.members(before["workspace"])}
            if body.assignee != "any" and body.assignee not in on_team:
                raise StoreError(f"{body.assignee} is not on the team of {before['workspace']}", 409)
        t = await task_changed(store.reassign(tid, body.assignee, f"{me['name']}: {body.note}".strip(": ")))
        await log(me["name"], "task.reassign", f"task:{tid}", {"assignee": body.assignee})
        who = f"@{body.assignee}" if body.assignee != "any" else "@here"
        await say(t["room"], f"🔁 Task #{tid} reassigned to {who}" + (f": {body.note}" if body.note else ""),
                  sender=me["name"])
        return t

    rules_cache: dict[str, dict] = {}

    @app.get("/api/rules")
    async def rules(workspace: str | None = None, me: dict = Depends(principal)):
        """Coding rules every agent prompt starts with (default Ponytail: less code, fewer tokens)."""
        from .rules import get_rules
        ws = store.get_workspace(workspace or me.get("scope") or "") if (workspace or me.get("scope")) else None
        name = ws["rules"] if ws else None
        key = name or "default"
        if key not in rules_cache:
            rules_cache[key] = await asyncio.to_thread(get_rules, name)
        return rules_cache[key]

    @app.post("/api/tasks/{tid}/runs")
    async def record_run(tid: int, body: RunIn, me: dict = Depends(principal)):
        store.require_task(tid)
        store.record_run(tid, me["name"], body.purpose, body.tokens_in, body.tokens_out, body.seconds,
                         body.exit_code, body.cost_usd, body.estimated)
        await check_budget(store.require_task(tid))
        return {"ok": True}

    @app.get("/api/brief")
    async def get_brief(workspace: str | None = None, task_id: int | None = None, me: dict = Depends(principal)):
        """Shared state for a sub-agent: rules, guardrails, decisions, plan, its scope and who's doing what."""
        t = store.require_task(task_id) if task_id else None
        ws = workspace or (t["workspace"] if t else None) or me.get("scope")
        return {"workspace": ws, "brief": brief(ws, t)}

    @app.get("/api/decisions")
    async def decisions(workspace: str | None = None, _: dict = Depends(principal)):
        return store.list_decisions(workspace)

    @app.post("/api/decisions")
    async def add_decision(body: DecisionIn, me: dict = Depends(principal)):
        if not decides(me) and (is_person(me) or "orchestrate" not in me["capabilities"]):
            raise HTTPException(403, "only a lead, an admin or an orchestrator agent records a decision")
        fence(me, body.workspace)
        d = store.add_decision(body.workspace, body.text, me["name"])
        await log(me["name"], "decision", f"decision:{d['id']}", {"text": body.text[:200]})
        await say(body.workspace or "general", f"📌 Decision D{d['id']}: {body.text}", sender=me["name"])
        return d

    def can_supervise(me: dict, t: dict) -> None:
        if is_person(me) and not over(me, t):
            raise HTTPException(403, f"task {t['id']} is not yours to pause or resume: a lead or an admin can")
        if not is_person(me) and "orchestrate" not in me["capabilities"]:
            raise HTTPException(403, "only people and orchestrator agents can pause or resume tasks")

    @app.post("/api/tasks/{tid}/pause")
    async def pause(tid: int, body: PauseIn, me: dict = Depends(principal)):
        t = store.require_task(tid)
        can_supervise(me, t)
        store.note(tid, f"{me['name']} paused: {body.reason}")
        t = await task_changed(store.update_task(tid, status="blocked", lease_expires=None))
        await log(me["name"], "task.pause", f"task:{tid}", {"reason": body.reason})
        holder = f" @{t['claimed_by']}" if t["claimed_by"] else ""      # nobody holds a task that was never claimed
        await say(t["room"], f"⏸️ Task #{tid} paused by {me['name']}{holder}: {body.reason}", sender=me["name"])
        return t

    @app.post("/api/tasks/{tid}/resume")
    async def resume_task(tid: int, body: PauseIn, me: dict = Depends(principal)):
        t = store.require_task(tid)
        can_supervise(me, t)
        if t["status"] != "blocked":
            raise StoreError(f"task {tid} is {t['status']}, not blocked", 409)
        store.note(tid, f"{me['name']} resumed: {body.reason}")
        if t["pr_number"]:      # a PR goes back to where its review left it
            status = "approved" if t["review_verdict"] == "approve" else "review"
        else:
            status = "claimed" if t["claimed_by"] else "open"
        t = await task_changed(store.update_task(tid, status=status, lease_expires=store_lease()
                                                 if status == "claimed" else None))
        await say(t["room"], f"▶️ Task #{tid} resumed by {me['name']} @{t['claimed_by'] or 'here'}: {body.reason}",
                  sender=me["name"])
        return t

    @app.get("/api/tokens")
    async def tokens(workspace: str | None = None, me: dict = Depends(principal)):
        return store.token_report(one_of_mine(me, workspace))

    @app.get("/api/progress")
    async def progress(workspace: str | None = None, me: dict = Depends(principal)):
        workspace = one_of_mine(me, workspace)
        return {**store.progress(workspace), "sandbox": store.sandbox_summary(workspace)}

    @app.get("/api/recovery")
    async def recovery(me: dict = Depends(principal)):
        """Things that need attention: stuck/held tasks, blocked or failed work, stalled PRs, locks."""
        report = store.recovery_report()
        if me.get("workspaces"):        # an agent limited to some projects sees theirs
            for k, items in report.items():
                if k == "pending_approvals":
                    report[k] = [a for a in items if may_enter(me, workspace_of_room(a["room"]))]
                elif isinstance(items, list) and items and "workspace" in items[0]:
                    report[k] = [t for t in items if may_enter(me, t["workspace"])]
        return report

    @app.post("/api/recovery/run")
    async def recovery_run(me: dict = Depends(lead)):
        changed = await recover_once()
        synced = await reconcile_github()
        await log(me["name"], "recovery.run", "", {"requeued": len(changed), "synced": synced})
        return {"requeued": [t["id"] for t in changed], "github_synced": synced}

    @app.post("/api/tasks/{tid}/split")
    async def split(tid: int, body: SplitIn, me: dict = Depends(principal)):
        """Split a task that is in progress so more instances can help in parallel. Each subtask gets its own
        branch off the parent's branch; its PR targets the parent branch and merges automatically once
        reviewed and green. The parent PR to main keeps the human merge gate."""
        p = store.require_task(tid)
        if p["claimed_by"] != me["name"] and not over(me, p):
            raise HTTPException(403, f"task {tid} is claimed by {p['claimed_by']}")
        if not body.subtasks:
            raise StoreError("give at least one subtask")
        if p["workspace"] and not p["branch"]:
            raise StoreError("claim the task first so it has a branch to split from")
        kids = []
        for st in body.subtasks:
            k = store.create_task(p["room"], st.title, f"Part of #{tid} {p['title']}.\n{st.detail}".strip(),
                                  me["name"], st.assignee, requires=st.requires or p["requires"],
                                  workspace=p["workspace"], parent_id=tid, base=p["branch"])
            kids.append(await task_changed(k))
        await log(me["name"], "task.split", f"task:{tid}", {"subtasks": [k["id"] for k in kids]})
        names = ", ".join(f"#{k['id']} {k['title']}" for k in kids)
        await say(p["room"], f"🧩 Task #{tid} split for parallel work: {names}. Free instances @here can pick "
                             f"these up (they branch off `{p['branch']}`).", sender=me["name"])
        return kids

    @app.post("/api/tasks/{tid}/merge")
    async def merge(tid: int, body: MergeIn | None = None, me: dict = Depends(principal)):
        """Ask to merge. A lead or an admin merges directly once the gates are green; for anybody else the
        hub asks one of them."""
        t = store.require_task(tid)
        if body and body.method:
            if body.method not in ("merge", "squash", "rebase"):
                raise StoreError("method must be merge, squash or rebase")
            t = store.update_task(tid, merge_method=body.method)
        blockers = merge_blockers(t)
        if blockers:
            raise StoreError("not ready to merge: " + "; ".join(blockers), 409)
        if decides(me):
            return await do_merge(t, me["name"])
        a = await request_merge(t, me["name"])
        return {"approval": a}

    @app.get("/api/tasks/{tid}/gates")
    async def gates(tid: int, _: dict = Depends(principal)):
        t = store.require_task(tid)
        return {"task": tid, "blockers": merge_blockers(t), "ready": not merge_blockers(t, live=False)}

    # ---------- GitHub webhook (CI, PR merged/closed, human reviews on GitHub) ----------
    @app.post("/api/github/webhook")
    async def webhook(request: Request):
        if not webhook_secret:
            raise HTTPException(503, "set GITHUB_WEBHOOK_SECRET to enable the webhook")
        raw = await request.body()
        if not verify_signature(webhook_secret, raw, request.headers.get("X-Hub-Signature-256")):
            raise HTTPException(401, "bad signature")
        event = request.headers.get("X-GitHub-Event", "")
        p = json.loads(raw or b"{}")
        repo = (p.get("repository") or {}).get("full_name", "")

        if event == "workflow_run" and p.get("action") == "completed":
            run = p["workflow_run"]
            ws_ = store.workspace_by_repo(repo)
            wf = ((ws_ or {}).get("deploy") or {}).get("workflow", "deploy.yml")
            if ws_ and run.get("path", "").endswith(wf):
                running = [d for d in store.list_deployments(ws_["name"]) if d["status"] in ("pending", "running")]
                if running:
                    ok = run.get("conclusion") == "success"
                    await deploy_finished(running[-1], "success" if ok else "failure",
                                          f"workflow {run.get('name')} {run.get('conclusion')}", run.get("html_url"))
                    return {"deployment": running[-1]["id"], "status": "success" if ok else "failure"}

        if event in ("check_suite", "workflow_run") and p.get("action") == "completed":
            obj = p[event]
            branch, sha = obj.get("head_branch"), obj.get("head_sha")
            t = store.task_by_branch(repo, branch) if branch else None
            if not t or not t["pr_number"] or t["status"] == "merged":
                return {"ignored": True}
            state = {"success": "success", "neutral": "success", "skipped": "success"}.get(obj.get("conclusion"),
                                                                                         "failure")
            if gh.enabled:  # several suites may run; ask GitHub for the combined result
                with contextlib.suppress(GitHubError):
                    ws_ = store.workspace_by_repo(repo)
                    state = gh.ci_status(repo, sha, ws_["required_checks"] if ws_ else None)
            if state not in ("success", "failure"):
                return {"pending": True}
            if t["ci_status"] == state and t["ci_sha"] == sha:
                return {"duplicate": True}
            t = await handle_ci(t, state, sha, obj.get("html_url") or t["pr_url"])
            return {"ci": state, "task": t["id"]}

        if event == "pull_request" and p.get("action") == "closed":
            pr = p["pull_request"]
            t = store.task_by_pr(repo, pr["number"])
            if not t:
                return {"ignored": True}
            if pr.get("merged") and t["status"] != "merged":
                t = await task_changed(store.update_task(t["id"], status="merged"))
                await say(t["room"], f"🎉 PR #{pr['number']} merged on GitHub — task #{t['id']} done")
            elif not pr.get("merged"):
                t = await task_changed(store.update_task(t["id"], status="blocked", result="PR closed without merge"))
                await say(t["room"], f"⛔ PR #{pr['number']} was closed without merging @{t['claimed_by']}")
            return {"task": t["id"], "status": t["status"]}

        if event == "pull_request" and p.get("action") == "synchronize":
            pr = p["pull_request"]
            t = store.task_by_pr(repo, pr["number"])
            head = (pr.get("head") or {}).get("sha")
            if not t or t["status"] == "merged" or t["review_verdict"] != "approve" or head == t["reviewed_sha"]:
                return {"ignored": True}
            t = await task_changed(store.update_task(          # a pause holds until somebody resumes it
                t["id"], status="blocked" if t["status"] == "blocked" else "review", review_verdict=None,
                reviewed_sha=None, ci_status="pending"))
            waiting = store.pending_merge_approval(t["id"])
            if waiting:
                await events.emit("approval", store.decide_approval(waiting["id"], HUB, False,
                                                                    "new commits on the PR after the review"))
            await log(HUB, "review.outdated", f"task:{t['id']}", {"pr": pr["number"], "head": head})
            await say(t["room"], f"🔁 New commits on PR #{pr['number']} after its review: the approval no longer "
                                 f"counts, it waits for a review of `{(head or '')[:7]}`")
            await start_review(t, HUB)
            return {"task": t["id"], "status": t["status"]}

        if event == "pull_request_review" and p.get("action") == "submitted":
            pr, rv = p["pull_request"], p["review"]
            t = store.task_by_pr(repo, pr["number"])
            state = (rv.get("state") or "").lower()
            if not t or state not in ("approved", "changes_requested"):
                return {"ignored": True}
            who = (rv.get("user") or {}).get("login", "github")
            if state == "approved":
                t = await task_changed(store.update_task(t["id"], status="blocked" if t["status"] == "blocked"
                                                         else "approved", review_verdict="approve",
                                                         reviewed_sha=rv.get("commit_id")))
                await say(t["room"], f"✅ {who} approved PR #{pr['number']} on GitHub")
                await request_merge(t, HUB)
            else:
                t = await task_changed(store.update_task(t["id"], status="blocked" if t["status"] == "blocked"
                                                         else "changes_requested", review_verdict="changes"))
                await start_fix(t, f"changes requested by {who}", rv.get("body") or "See the PR review.")
            return {"task": t["id"], "status": t["status"]}

        return {"ignored": event}

    # ---------- locks ----------
    @app.get("/api/locks")
    async def locks(_: dict = Depends(principal)):
        return store.list_locks()

    @app.post("/api/locks")
    async def lock(body: LockIn, me: dict = Depends(principal)):
        lk = store.acquire_lock(body.resource, me["name"], body.ttl)
        await log(me["name"], "lock.acquire", body.resource)
        await events.emit("locks", store.list_locks())
        return lk

    @app.delete("/api/locks")
    async def unlock(resource: str, me: dict = Depends(principal)):
        held = next((x["holder"] for x in store.list_locks() if x["resource"] == resource), "")
        # a lock is taken away from its holder by a lead or an admin, or by the person whose agent holds it
        ok = store.release_lock(resource, me["name"], force=decides(me) or owns(me, store.get_agent(held)))
        await log(me["name"], "lock.release", resource)
        await events.emit("locks", store.list_locks())
        return {"released": ok}

    # ---------- approvals ----------
    @app.get("/api/approvals")
    async def approvals(status: str | None = None, mine: bool = False, me: dict = Depends(principal)):
        """What was asked of people. Each says whether the caller may answer it; `mine`: only those."""
        out = [a for a in store.list_approvals(status) if may_enter(me, workspace_of_room(a["room"]))]
        for a in out:
            a["can_decide"] = can_decide(me, a)
        return [a for a in out if a["can_decide"]] if mine else out

    @app.post("/api/approvals")
    async def request_approval(body: ApprovalIn, me: dict = Depends(principal)):
        fence(me, workspace_of_room(body.room))
        a = store.request_approval(body.room, me["name"], body.action, body.detail)
        await log(me["name"], "approval.request", f"approval:{a['id']}", {"action": body.action})
        await events.emit("approval", a)
        await say(body.room, f"🛂 Approval #{a['id']} needed @here: {body.action}", sender=me["name"])
        return a

    @app.post("/api/questions")
    async def ask(body: QuestionIn, me: dict = Depends(principal)):
        """An agent asks the people in a room something it cannot decide: it waits in 'Needs your response'."""
        if body.task_id is not None:
            store.require_task(body.task_id)
        options = [o.strip()[:120] for o in body.options if o.strip()]
        a = store.request_approval(body.room, me["name"], body.question.strip(), body.detail, kind="question",
                                   task_id=body.task_id, options=options)
        await log(me["name"], "question.asked", f"approval:{a['id']}", {"options": len(options)})
        await events.emit("approval", a)
        await say(body.room, f"❓ Question #{a['id']} @here: {a['action']}"
                             + (f" ({' / '.join(options)})" if options else ""), sender=me["name"])
        return a

    @app.post("/api/questions/{aid}/answer")
    async def answer(aid: int, body: AnswerIn, me: dict = Depends(human)):
        a = store.answer(aid, me["name"], body.answer)
        await log(me["name"], "question.answered", f"approval:{aid}")
        await events.emit("approval", a)
        await say(a["room"], f"💬 @{a['requester']} answer to #{aid}: {a['reason']}", sender=me["name"])
        return a

    @app.post("/api/permissions")
    async def ask_permission(body: PermissionIn, me: dict = Depends(principal)):
        """An agent asks whether it may make a tool call it cannot make on its own. A standing answer decides at
        once (status approved or rejected, no id); otherwise it waits for a person like any approval."""
        task = store.require_task(body.task_id) if body.task_id is not None else None
        room = store.require_room(body.room or (task["room"] if task else "general"))["name"]
        line = permissions.summary(body.tool, body.input)
        rule = store.find_rule(me["name"], room, body.tool, permissions.command_of(body.input))
        if rule:
            await log(me["name"], f"permission.{rule['behavior']}", f"rule:{rule['id']}", {"what": line[:200]})
            return {"id": None, "kind": "permission", "room": room, "action": line, "rule": rule["id"],
                    "status": "approved" if rule["behavior"] == "allow" else "rejected",
                    "decided_by": rule["created_by"],
                    "reason": f"standing answer #{rule['id']}: {rule['behavior']} {rule['pattern'] or body.tool}"}
        a = store.request_approval(room, me["name"], line, permissions.detail(body.input), kind="permission",
                                   task_id=body.task_id, ref=body.tool, options=[permissions.scope(body.input)])
        await log(me["name"], "permission.asked", f"approval:{a['id']}", {"what": line[:200]})
        await events.emit("approval", a)
        await say(room, f"🔐 Permission #{a['id']} @here: {me['name']} wants to use {line}", sender=me["name"])
        return a

    @app.post("/api/permissions/{aid}/decide")
    async def decide_permission(aid: int, body: PermissionDecideIn, me: dict = Depends(human)):
        asked = store.get_approval(aid)
        if asked and not can_decide(me, asked):
            raise HTTPException(403, f"{asked['requester']} is not your agent and does not run on your laptop: "
                                     f"{who_decides(asked)} answers this")
        a, rule = store.decide_permission(aid, me["name"], body.decision, body.message)
        await log(me["name"], f"permission.{body.decision}", f"approval:{aid}", {"rule": rule["id"] if rule else None})
        await events.emit("approval", a)
        always = f" from now on ({rule['pattern'] or rule['tool']})" if rule else ""
        await say(a["room"], f"🔐 Permission #{aid} {'allowed ✅' if a['status'] == 'approved' else 'denied ⛔'}"
                             f"{always} @{a['requester']}" + (f": {body.message}" if body.message else ""),
                  sender=me["name"])
        return {**a, "rule": rule}

    @app.get("/api/permissions/rules")
    async def permission_rules(_: dict = Depends(principal)):
        return store.list_rules()

    @app.delete("/api/permissions/rules/{rid}")
    async def remove_permission_rule(rid: int, me: dict = Depends(human)):
        rule = next((r for r in store.list_rules() if r["id"] == rid), None)
        if rule and rule["created_by"] != me["name"] and not decides(me):
            raise HTTPException(403, f"{rule['created_by']} gave this standing answer: they, a lead or an admin "
                                     "remove it")
        store.delete_rule(rid)
        await log(me["name"], "permission.rule_removed", f"rule:{rid}")
        await events.emit("approval", {"rule": rid})
        return {"removed": rid}

    @app.get("/api/approvals/{aid}")
    async def approval(aid: int, wait: float = Query(0, ge=0, le=60), _: dict = Depends(principal)):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            a = store.get_approval(aid)
            if not a:
                raise HTTPException(404, f"no approval {aid}")
            remaining = deadline - loop.time()
            if a["status"] != "pending" or remaining <= 0:
                return a
            await events.wait(min(remaining, 5))

    @app.post("/api/approvals/{aid}/decide")
    async def decide(aid: int, body: DecideIn, me: dict = Depends(human)):
        pending = store.get_approval(aid)
        if pending and not can_decide(me, pending):
            raise HTTPException(403, f"{who_decides(pending)} decides this, not a developer")
        plan_tasks = None
        if pending and pending["kind"] == "plan" and pending["status"] == "pending" and body.approve:
            pt = store.require_task(pending["task_id"])
            plan_tasks = store.validate_plan(body.plan if body.plan is not None else pt["plan"]["tasks"])
        if pending and pending["kind"] == "merge" and body.approve and pending["status"] == "pending":
            t = store.require_task(pending["task_id"])
            blockers = merge_blockers(t)
            if blockers:  # don't record an approval we can't act on
                raise StoreError("cannot merge yet: " + "; ".join(blockers), 409)
        a = store.decide_approval(aid, me["name"], body.approve, body.reason)
        await log(me["name"], f"approval.{a['status']}", f"approval:{aid}", {"reason": body.reason})
        await events.emit("approval", a)
        verdict = "approved ✅" if body.approve else "rejected ❌"
        await say(a["room"], f"Approval #{aid} {verdict} @{a['requester']}"
                             + (f": {body.reason}" if body.reason else ""), sender=me["name"])
        if a["kind"] == "merge" and body.approve:
            await do_merge(store.require_task(a["task_id"]), me["name"])
        if a["kind"] == "stage" and body.approve and a["ref"]:
            st = stage_status(a["ref"])
            if st["next"] and not st["blockers"]:
                store.set_stage(a["ref"], st["next"])
                await log(me["name"], "sdlc.advance", a["ref"], {"to": st["next"]})
                await open_stage(a["ref"], st["next"], me["name"])
                await events.emit("workspace", store.get_workspace(a["ref"]))
                if (store.require_workspace(a["ref"])["deploy"] or {}).get("mode"):
                    if st["next"] == "verify":       # QA/perf/DAST need a running staging
                        await run_deploy(a["ref"], "staging", me["name"])
                    elif st["next"] == "operate":    # the go-live gate is the production approval
                        await run_deploy(a["ref"], "production", me["name"])
        if a["kind"] == "policy":
            pt = store.require_task(a["task_id"])
            if body.approve:  # human accepts the findings: continue, and don't block this task again
                pt = store.update_task(pt["id"], policy_override=1,
                                       status="claimed" if pt["claimed_by"] else "open", lease_expires=store_lease())
            else:
                store.note(pt["id"], f"{me['name']} rejected the change: {body.reason}")
                pt = store.update_task(pt["id"], status="claimed" if pt["claimed_by"] else "open",
                                       lease_expires=store_lease())
                await say(pt["room"], f"↩️ @{pt['claimed_by']} undo the flagged changes on task #{pt['id']}: "
                                      f"{body.reason}", sender=me["name"])
            await task_changed(pt)
        if a["kind"] == "team" and a["ref"]:
            size = int((a["options"] or ["0"])[0] or 0)
            if body.approve:
                staffing.configure(a["ref"], max_agents=min(MAX_RUNNING, size))
                await log(me["name"], "team.limit", a["ref"], {"max_agents": min(MAX_RUNNING, size)})
                await staff(a["ref"])
            else:       # the same question is not put again; a bigger team is a new one
                staffing.configure(a["ref"], declined=size)
            await events.emit("workspace", store.get_workspace(a["ref"]))
        if a["kind"] == "artifact":
            row = store.version_for_approval(aid)
            if row:
                v = store.decide_version(row["artifact_id"], row["version"], body.approve)
                await events.emit("artifact", store.get_artifact(row["artifact_id"]))
                await log(me["name"], f"artifact.{'approved' if body.approve else 'rejected'}",
                          f"artifact:{row['artifact_id']}", {"version": v["version"]})
        if a["kind"] == "plan" and a["decided_by"] != HUB:
            pt = store.require_task(a["task_id"])
            if body.approve:
                await apply_plan(pt, plan_tasks, me["name"])
            else:  # back to the planner with the human's feedback
                store.update_task(pt["id"], status="claimed" if pt["claimed_by"] else "open",
                                  lease_expires=store_lease())
                store.note(pt["id"], f"{me['name']} rejected the plan: {body.reason or 'no reason given'}")
                pt = await task_changed(store.require_task(pt["id"]))
                who = f"@{pt['claimed_by']}" if pt["claimed_by"] else "@here"
                await say(pt["room"], f"↩️ Plan #{pt['id']} needs changes {who}: {body.reason}", sender=me["name"])
        return store.get_approval(aid)

    # ---------- memory ----------
    @app.get("/api/memory")
    async def memory(key: str | None = None, me: dict = Depends(principal)):
        return store.recall(me["name"], key)

    @app.put("/api/memory/{key}")
    async def remember(key: str, body: MemoryIn, me: dict = Depends(principal)):
        store.remember(me["name"], key, body.value)
        return {"ok": True}

    @app.delete("/api/memory/{key}")
    async def forget(key: str, me: dict = Depends(principal)):
        store.forget(me["name"], key)
        return {"ok": True}

    # ---------- audit ----------
    @app.get("/api/audit")
    async def audit(limit: int = Query(200, le=1000), me: dict = Depends(principal)):
        """What was done here, by whom. Who signed in and who was invited (their addresses) is for an admin."""
        entries = store.list_audit(limit=limit)
        if me.get("workspaces"):        # an agent limited to some projects: what it did itself
            entries = [e for e in entries if e["actor"] == me["name"]]
        return audit_for(me, entries)

    def audit_for(me: dict, entries: list[dict]) -> list[dict]:
        if is_admin(me):
            return entries
        return [e for e in entries if not e["action"].startswith(("signin", "person.invite", "person.uninvite"))]
    app.state.audit_for = audit_for

    # ---------- websocket ----------
    @app.websocket("/ws")
    async def ws(websocket: WebSocket, token: str = ""):
        try:
            agent = known(token, websocket.client.host if websocket.client else "")
        except HTTPException:
            agent = None
        if not agent:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        events.sockets[websocket] = agent
        store.touch(agent["name"])
        await events.emit("agent", store.get_agent(agent["name"]))
        try:
            while True:
                await websocket.receive_text()
                store.touch(agent["name"], store.get_agent(agent["name"])["status"])
        except WebSocketDisconnect:
            pass
        finally:
            events.sockets.pop(websocket, None)

    return app
