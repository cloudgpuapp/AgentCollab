"""The hub's state: agents, rooms, messages, workspaces, tasks, locks, approvals, documents, memory, audit.

Stored in PostgreSQL or SQLite (see db.py). The SQL here is the portable subset both understand:
`?` placeholders, `on conflict` upserts, one statement per transaction.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from typing import Any

from .db import add_missing_columns, connect, schema_columns
from .people import ACCESS, MACHINE_TOKEN, PERSON_TOKEN
from .permissions import DECISIONS, SAID, allows, denies

# runtime -> (vendor, surface). Desktop and terminal versions of one tool are separate agents.
RUNTIMES: dict[str, tuple[str, str]] = {
    "claude-desktop": ("anthropic", "desktop"),
    "claude-code": ("anthropic", "terminal"),
    "claude-code-ide": ("anthropic", "ide"),
    "codex-app": ("openai", "desktop"),
    "codex-ide": ("openai", "ide"),
    "codex-cli": ("openai", "terminal"),
    "chatgpt-desktop": ("openai", "desktop"),
    "qoder": ("alibaba", "ide"),
    "qoder-cli": ("alibaba", "terminal"),
    "qwen-code": ("alibaba", "terminal"),
    "gemini-cli": ("google", "terminal"),
    "copilot-cli": ("github", "terminal"),
    "cursor": ("cursor", "ide"),
    "opencode": ("opencode", "terminal"),
    "claude-reasoning": ("self-hosted", "terminal"),   # github.com/mahi80/claudeReasoning on open models
    "web": ("human", "web"),
    "custom": ("custom", "terminal"),
}

# Statuses a task can be in. Agents set the first four; the hub sets the PR-pipeline ones.
AGENT_STATUSES = ("done", "failed", "blocked", "open")
TASK_STATUSES = ("open", "claimed", "mr_review", "review", "changes_requested", "approved", "merged", "done", "failed",
                 "blocked")
FINISHED = ("done", "merged")
LEASE_SECONDS = 15 * 60
MAX_ATTEMPTS = 3
LOGIN_PREFIX = "ac_login_"          # a browser session token, as opposed to an agent's or a person's own
LOGIN_SECONDS = 7 * 86400           # how long a sign-in lasts

SCHEMA = """
create table if not exists agents(
    id integer primary key,
    name text unique not null,
    kind text not null default 'agent',          -- agent | human
    runtime text not null default 'custom',
    vendor text not null default 'custom',
    surface text not null default 'terminal',    -- desktop | ide | terminal | web
    capabilities text not null default '[]',
    workspaces text not null default '[]',        -- allow-list; empty = may work in any workspace
    roles text not null default '[]',             -- architect, backend, frontend, devops, secops, qa…
    token text unique not null,                   -- its hash (sha256:…), never the token itself
    status text not null default 'offline',
    last_seen real,
    created_at real not null,
    owner text not null default '',               -- an agent: the person who registered it ('agentcollab': the hub)
    access text not null default '',              -- a person: developer | lead | admin
    disabled integer not null default 0           -- a person who was removed: no sign-in, no token works
);
create table if not exists person_tokens(       -- a person's own tokens, for a terminal: made and revoked by them
    id integer primary key,
    person text not null,
    name text not null default '',                -- what the person called it ("laptop")
    token text not null,                          -- its hash (sha256:…), never the token itself
    created_at real not null,
    last_used real
);
create index if not exists ix_person_tokens_token on person_tokens(token);
create table if not exists invites(             -- who an admin let in: an address, or '@domain', and with which access
    id integer primary key,
    email text not null,
    access text not null default 'developer',
    name text not null default '',                -- the person this address is here, if the admin said
    invited_by text not null,
    created_at real not null,
    accepted_at real,
    accepted_by text
);
create table if not exists rooms(
    id integer primary key,
    name text unique not null,
    topic text not null default '',
    workspace text,                               -- project this room belongs to (null = cross-project)
    created_by text not null,
    created_at real not null
);
create table if not exists room_members(
    room text not null,
    agent text not null,
    primary key(room, agent)
);
create table if not exists messages(
    id integer primary key,
    room text not null,
    sender text not null,
    text text not null,
    mentions text not null default '[]',
    kind text not null default 'chat',
    created_at real not null
);
create index if not exists ix_messages_room on messages(room, id);
create table if not exists workspaces(
    id integer primary key,
    name text unique not null,
    repo text not null,                           -- owner/name on GitHub
    default_branch text not null default 'main',
    ci_required integer not null default 1,
    review_required integer not null default 1,
    merge_method text not null default 'squash',
    required_checks text not null default '[]',   -- CI check names that must pass (e.g. pylint, bandit, sonarqube)
    rules text not null default 'ponytail',       -- coding rules injected into agent prompts: ponytail | none
    policy text not null default '{}',            -- orchestrator guardrail overrides (see policy.DEFAULT_POLICY)
    stage text not null default '',               -- architect mode: discovery … operate ('' = not used)
    deploy text not null default '{}',            -- {"mode": "github", "workflow": "deploy.yml"} or command mode
    pre_push_review integer not null default 0,   -- internal MR: another agent approves before anything is pushed
    twin text not null default '{}',              -- mirrors in real systems: {"jira": {...}, "confluence": {...}}
    sandbox text not null default '{}',           -- per-task Docker environment: {"compose": ..., "test": [...]}
    staffing text not null default '{}',          -- the architect's team and how many the hub may run (staffing.py)
    created_at real not null
);
create table if not exists tasks(
    id integer primary key,
    room text not null,
    title text not null,
    detail text not null default '',
    kind text not null default 'work',            -- work | review | fix | plan | doc
    stage text,                                   -- SDLC stage that created it
    deliverable text,                             -- doc tasks: project document name it must produce
    parent_id integer,
    assignee text not null default 'any',
    requires text not null default '[]',          -- capabilities the claimer must have
    exclude_agent text,                           -- e.g. the author can't review their own PR
    status text not null default 'open',
    created_by text not null,
    claimed_by text,
    result text,
    depends_on text not null default '[]',
    workspace text,
    branch text,
    base text,
    pr_number integer,
    pr_url text,
    ci_status text,                               -- pending | success | failure
    ci_sha text,
    ci_url text,
    review_verdict text,                          -- approve | changes
    reviewed_sha text,                            -- the PR head the approving review saw
    read_by text not null default '{}',           -- review tasks: who read which PR head ({reader: sha})
    claimed_instance text,                        -- which running copy holds it
    lease_expires real,                           -- claim expires unless the holder heartbeats
    attempts integer not null default 0,
    progress text not null default '',            -- checkpoint notes, survive crashes and handoffs
    plan text not null default '',                -- plan tasks: proposed breakdown (JSON) awaiting a human
    live_diff text not null default '',           -- uncommitted changes streamed by the worker (in progress)
    paths text not null default '[]',             -- scope: globs this task may change (drift outside = violation)
    violations text not null default '[]',        -- current orchestrator policy findings
    policy_override integer not null default 0,   -- a human accepted the blocking findings
    mr_approved integer not null default 0,       -- internal (pre-push) MR approved by a reviewer agent
    mr_digest text,                               -- what that MR changes: blobs by path (JSON), or "lines:<sha256>"
    merge_method text,                            -- per-PR override: merge | squash | rebase
    merge_sha text,                               -- commit created by the merge (for cherry-picks)
    source_sha text,                              -- cherry-pick tasks: the commit to apply
    live_diff_at real,
    mr_base text,                                 -- internal MR: the commit its diff applies to
    jira_key text,                                -- the Jira issue that mirrors this task (APP-12)
    jira_url text,
    created_at real not null,
    updated_at real not null
);
create index if not exists ix_tasks_branch on tasks(workspace, branch);
create table if not exists sessions(            -- one row per running instance of an agent
    instance text primary key,
    agent text not null,
    workspace text,
    cwd text not null default '',
    host text not null default '',
    client text not null default '',
    last_seen real not null
);
create table if not exists logins(              -- a person's browser session, started by signing in (Google)
    token text primary key,                       -- its hash (sha256:…), never the token itself
    agent text not null,
    via text not null default 'google',
    email text not null default '',
    created_at real not null,
    expires_at real not null
);
create table if not exists identities(          -- which account at a sign-in provider is which person here
    provider text not null,
    subject text not null,                        -- the provider's own, stable id for the account
    email text not null default '',
    agent text not null,
    created_at real not null,
    primary key(provider, subject)
);
create table if not exists locks(
    resource text primary key,
    holder text not null,
    expires_at real not null
);
create table if not exists approvals(
    id integer primary key,
    room text not null,
    requester text not null,
    action text not null,
    detail text not null default '',
    kind text not null default 'generic',         -- generic|merge|plan|artifact|policy|stage|question|permission
    options text not null default '[]',           -- a question's choices; a permission: how far "always" reaches
    ref text,                                     -- the workspace of a stage approval; the tool of a permission
    task_id integer,
    status text not null default 'pending',
    decided_by text,
    reason text,
    created_at real not null,
    decided_at real
);
create table if not exists fleet(               -- the agents a machine's daemon is asked to keep running
    agent text primary key,
    machine text not null,
    preset text not null,                         -- the CLI its worker runs: claude | qwen | codex | gemini | opencode
    parallel integer not null default 1,
    ask_permission integer not null default 0,
    desired text not null default 'run',          -- run | stop
    managed integer not null default 0,           -- 1: the hub starts and stops it as the project's work needs
    supervise integer not null default 0,         -- 1: its machine also runs the supervisor for it
    idle_since real,                              -- a managed worker with nothing to do, since when
    updated_by text not null,
    updated_at real not null
);
create table if not exists machines(            -- a daemon on somebody's computer, as it last reported
    name text primary key,
    host text not null default '',
    version text not null default '',
    repos text not null default '{}',             -- project -> where its clone is on that machine
    report text not null default '[]',            -- per worker: agent, project, state, since, restarts, error
    clis text not null default '[]',              -- the agent CLIs found on that machine's PATH
    last_seen real not null,
    owner text not null default '',               -- the person whose laptop it is: who first reported as it
    token text not null default '',               -- the hash of the laptop's own token, when it was given one
    accept integer not null default 0,            -- how many agents the hub may start here by itself (0: none)
    accept_in text not null default '[]'          -- ... and for which projects ([]: every project it has a clone of)
);
create table if not exists permission_rules(    -- a person's standing answer to an agent's permission requests
    id integer primary key,
    agent text not null,
    room text not null,
    tool text not null,
    pattern text not null default '',             -- a command's first words ("git push"); '' = every use of the tool
    behavior text not null,                       -- allow | deny
    created_by text not null,
    created_at real not null
);
create table if not exists artifacts(           -- project documents: BRD, reviews, emails, notes, decks
    id integer primary key,
    workspace text,
    name text not null,
    kind text not null default 'doc',             -- brd | review | email | notes | slides | spec | doc | skill | other
    current_version integer,
    created_by text not null,
    created_at real not null,
    unique(workspace, name)
);
create table if not exists artifact_versions(
    id integer primary key,
    artifact_id integer not null,
    version integer not null,
    filename text not null,
    path text not null,
    sha256 text not null,
    size integer not null,
    text text not null default '',
    summary text not null default '',
    author text not null,
    status text not null default 'current',       -- current | proposed | superseded | rejected
    approval_id integer,
    task_id integer,
    created_at real not null,
    unique(artifact_id, version)
);
create table if not exists artifact_notes(        -- agents' analysis and humans' comments on a document
    id integer primary key,
    artifact_id integer not null,
    version integer,
    author text not null,
    text text not null,
    created_at real not null
);
create table if not exists task_runs(           -- every agent run: tokens, time, outcome (spot token waste)
    id integer primary key,
    task_id integer not null,
    agent text not null,
    purpose text not null default 'work',         -- work | fix | review | plan | checks-fix | mention
    tokens_in integer not null default 0,
    tokens_out integer not null default 0,
    cost_usd real,
    seconds real not null default 0,
    exit_code integer not null default 0,
    estimated integer not null default 1,         -- 1 = tokens estimated from text size
    created_at real not null
);
create table if not exists deployments(
    id integer primary key,
    workspace text not null,
    environment text not null,                    -- preview | staging | production
    status text not null default 'pending',       -- pending | running | success | failure
    mode text not null,
    url text,
    detail text not null default '',
    requested_by text not null,
    created_at real not null,
    updated_at real not null
);
create table if not exists links(               -- twin registry: a hub object and its counterpart in a real system
    id integer primary key,
    system text not null,                         -- jira | confluence
    kind text not null,                           -- task | artifact
    local_id integer not null,
    remote_id text not null,                      -- issue key (APP-12) or page id; 'pending:<marker>' while creating
    url text not null default '',
    workspace text,
    synced text not null default '{}',            -- what was last pushed to, or seen on, the other side (JSON)
    error text not null default '',               -- last sync problem (shown in the UI)
    created_at real not null,
    updated_at real not null
);
create unique index if not exists ux_links_local on links(system, kind, local_id);
create index if not exists ix_links_remote on links(system, remote_id);
create table if not exists sandbox_runs(        -- evidence: what a worker ran in a task's Docker sandbox
    id integer primary key,
    task_id integer not null,
    agent text not null,
    purpose text not null default 'work',         -- work | review
    status text not null,                         -- passed | failed | error
    command text not null default '',
    services text not null default '[]',
    output text not null default '',              -- tail of the test output
    logs text not null default '',                -- tail of the service logs
    commit_sha text,
    duration real not null default 0,
    created_at real not null
);
create index if not exists ix_sandbox_task on sandbox_runs(task_id);
create table if not exists patches(             -- internal MR: the change as bytes git applies (encoded), one per task
    task_id integer not null,
    base_sha text,
    patch text not null,
    created_at real not null
);
create unique index if not exists ux_patches_task on patches(task_id);
create table if not exists decisions(           -- shared project decisions every agent must follow (ADR-lite)
    id integer primary key,
    workspace text,
    text text not null,
    author text not null,
    created_at real not null
);
create table if not exists memory(
    agent text not null,
    key text not null,
    value text not null,
    updated_at real not null,
    primary key(agent, key)
);
create table if not exists audit(
    id integer primary key,
    actor text not null,
    action text not null,
    target text not null default '',
    detail text not null default '{}',
    created_at real not null
);
"""

# Task rows travel in every listing, event and tool result, so a task's diff (up to 300 KB) stays behind:
# has_live_diff says there is one, Store.live_diff() fetches it. Column names come from the schema above.
_TASK_COLUMNS = ", ".join(c for c in schema_columns(SCHEMA)["tasks"] if c != "live_diff")
_TASKS = "select " + _TASK_COLUMNS + ", (live_diff <> '') as has_live_diff from tasks"  # noqa: S608 # nosec B608

MENTION_RE = re.compile(r"@([A-Za-z0-9_.\-]+)")
NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")


class StoreError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> float:
    return time.time()


def _kept(token: str) -> str:
    """What the database keeps of a token: enough to recognise it when it is presented, of no use to someone
    who reads the table. Tokens are long random strings, so a plain hash is enough (nothing to guess)."""
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def _row(r: dict | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    for k in ("capabilities", "mentions", "depends_on", "requires", "workspaces", "required_checks", "paths",
              "violations", "roles", "options", "report", "clis", "accept_in", "read_by"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k])
    if d.get("plan"):
        d["plan"] = json.loads(d["plan"])
    if isinstance(d.get("policy"), str):
        d["policy"] = json.loads(d["policy"])
    for k in ("deploy", "twin", "sandbox", "synced", "repos", "staffing"):
        if isinstance(d.get(k), str):
            d[k] = json.loads(d[k])
    if isinstance(d.get("services"), str):
        d["services"] = json.loads(d["services"])
    for k in ("ci_required", "review_required", "pre_push_review", "has_live_diff", "ask_permission", "managed",
              "supervise", "disabled"):
        if k in d:
            d[k] = bool(d[k])
    d.pop("token", None)
    return d


def check_name(name: str, what: str = "name") -> str:
    if not NAME_RE.match(name or ""):
        raise StoreError(f"invalid {what} {name!r}: use letters, digits, '_', '-', '.' (max 64)")
    return name


def slug(text: str, n: int = 32) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-") or "task"


class Store:
    def __init__(self, path: str = "agentcollab.db", lease_seconds: float = LEASE_SECONDS,
                 max_attempts: int = MAX_ATTEMPTS):
        self._cols: set[str] | None = None
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.path = path                      # a SQLite file path or a postgresql:// URL
        self._lock = threading.RLock()
        self.db = connect(path)
        self.db.init_schema(SCHEMA)
        self.migrated = add_missing_columns(self.db, SCHEMA)  # a database from an older version gains new columns
        self.hashed = self._hash_stored_tokens()

    def _hash_stored_tokens(self) -> int:
        """Before 0.8 the table held tokens as they were issued. Replace each by its hash, once; the tokens
        people and agents hold keep working."""
        rows = self._q("select name, token from agents where substr(token, 1, 7) <> 'sha256:'")
        for r in rows:
            self._x("update agents set token=? where name=?", (_kept(r["token"]), r["name"]))
        return len(rows)

    def close(self) -> None:
        self.db.close()

    # ---------- helpers ----------
    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return self.db.query(sql, args)

    def _x(self, sql: str, args: tuple = ()) -> int:
        """Run a write; returns how many rows it changed."""
        with self._lock:
            return self.db.execute(sql, args)

    def _insert(self, sql: str, args: tuple = ()) -> int:
        """Insert into a table that has an `id` key; returns the new row's id."""
        with self._lock:
            return self.db.insert(sql, args)

    def audit(self, actor: str, action: str, target: str = "", detail: dict | None = None) -> None:
        self._x(
            "insert into audit(actor, action, target, detail, created_at) values(?,?,?,?,?)",
            (actor, action, target, json.dumps(detail or {}), _now()),
        )

    def list_audit(self, after: int = 0, limit: int = 200) -> list[dict]:
        rows = self._q("select * from audit where id > ? order by id desc limit ?", (after, limit))
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d["detail"])
            out.append(d)
        return out

    # ---------- agents ----------
    def register_agent(
        self, name: str, runtime: str = "custom", capabilities: list[str] | None = None, kind: str = "agent",
        token: str | None = None, workspaces: list[str] | None = None, roles: list[str] | None = None,
        owner: str = "", access: str = "",
    ) -> tuple[dict, str]:
        """An agent (with the person it belongs to), or a person (with their access: developer unless said)."""
        check_name(name, "agent name")
        if kind not in ("agent", "human"):
            raise StoreError("kind must be 'agent' or 'human'")
        access = (access or "developer") if kind == "human" else ""
        if access and access not in ACCESS:
            raise StoreError(f"access must be one of {', '.join(ACCESS)}")
        owner = owner if kind == "agent" else ""
        vendor, surface = RUNTIMES.get(runtime, ("custom", "terminal"))
        token = token or "ac_" + secrets.token_urlsafe(24)
        for w in workspaces or []:
            self.require_workspace(w)
        if roles:
            from .roles import ROLES, role_capabilities
            bad = [r for r in roles if r not in ROLES]
            if bad:
                raise StoreError(f"unknown roles {bad}; known: {', '.join(ROLES)}")
            capabilities = sorted(set(capabilities or []) | set(role_capabilities(roles)))
        try:
            self._x(
                "insert into agents(name, kind, runtime, vendor, surface, capabilities, workspaces, roles, token,"
                " created_at, owner, access) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, kind, runtime, vendor, surface, json.dumps(sorted(set(capabilities or []))),
                 json.dumps(sorted(set(workspaces or []))), json.dumps(sorted(set(roles or []))), _kept(token),
                 _now(), owner, access),
            )
        except self.db.integrity_error as exc:
            raise StoreError(f"agent {name!r} already exists", 409) from exc
        return self.get_agent(name), token

    def update_capabilities(self, name: str, capabilities: list[str]) -> dict:
        self._x("update agents set capabilities=? where name=?", (json.dumps(sorted(set(capabilities))), name))
        return self.get_agent(name)

    def update_workspaces(self, name: str, workspaces: list[str]) -> dict:
        for w in workspaces:
            self.require_workspace(w)
        self._x("update agents set workspaces=? where name=?", (json.dumps(sorted(set(workspaces))), name))
        return self.get_agent(name)

    # ---------- sessions (running instances) ----------
    def heartbeat_session(self, instance: str, agent: str, workspace: str | None, cwd: str = "", host: str = "",
                          client: str = "") -> None:
        self._x("insert into sessions(instance, agent, workspace, cwd, host, client, last_seen)"
                " values(?,?,?,?,?,?,?) on conflict(instance) do update set agent=excluded.agent,"
                " workspace=excluded.workspace, cwd=excluded.cwd, host=excluded.host, client=excluded.client,"
                " last_seen=excluded.last_seen", (instance, agent, workspace, cwd, host, client, _now()))

    def list_sessions(self, max_age: float = 300) -> list[dict]:
        self._x("delete from sessions where last_seen < ?", (_now() - 86400,))
        rows = self._q("select * from sessions where last_seen > ? order by agent, workspace", (_now() - max_age,))
        return [_row(r) for r in rows]

    def rotate_token(self, name: str) -> str:
        if not self.get_agent(name):
            raise StoreError(f"no agent {name!r}", 404)
        token = "ac_" + secrets.token_urlsafe(24)
        self._x("update agents set token=? where name=?", (_kept(token), name))
        self._x("delete from logins where agent=?", (name,))     # a new token ends every browser session too
        return token

    def agent_by_token(self, token: str) -> dict | None:
        """Who presents this token: an agent, or a person (the operator's token, a sign-in, or one of the tokens
        they made for a terminal). Nothing a removed person holds is worth anything. A laptop's token is not
        looked up here: it is no agent and no person (see machine_by_token)."""
        scripted = False
        r = self._q("select * from agents where token=?", (_kept(token),))
        if not r and token.startswith(LOGIN_PREFIX):              # a browser session started by signing in
            live = self._q("select agent from logins where token=? and expires_at > ?", (_kept(token), _now()))
            r = self._q("select * from agents where name=? and kind='human'", (live[0]["agent"],)) if live else []
        elif not r and token.startswith(PERSON_TOKEN):            # one a person made for their terminal
            own = self._q("select id, person, last_used from person_tokens where token=?", (_kept(token),))
            r = self._q("select * from agents where name=? and kind='human'", (own[0]["person"],)) if own else []
            if r and (own[0]["last_used"] or 0) < _now() - 60:    # when it was last used, to the minute
                self._x("update person_tokens set last_used=? where id=?", (_now(), own[0]["id"]))
            scripted = True
        a = _row(r[0]) if r else None
        if a and scripted:
            a["scripted"] = True        # a token in a terminal or a script, not a browser: the hub may slow it down
        return None if a and a["disabled"] else a

    # ---------- people: their access, their own tokens, who was let in ----------
    def people(self) -> list[dict]:
        return [_row(r) for r in self._q("select * from agents where kind='human' order by name")]

    def require_person(self, name: str) -> dict:
        a = self.get_agent(name)
        if not a or a["kind"] != "human":
            raise StoreError(f"no person {name!r} here", 404)
        return a

    def set_access(self, name: str, access: str) -> dict:
        if access not in ACCESS:
            raise StoreError(f"access must be one of {', '.join(ACCESS)}")
        self.require_person(name)
        self._x("update agents set access=?, disabled=0 where name=?", (access, name))
        return self.get_agent(name)

    def upgrade_people(self, operator: str) -> None:
        """People from before there was access keep what they had (everything), and the operator is an admin."""
        self._x("update agents set access='admin' where kind='human' and access=''")
        self._x("update agents set access='admin', disabled=0 where name=? and kind='human'", (operator,))
        self._x("update machines set owner=? where owner=''", (operator,))     # only the operator ran daemons then

    def remove_person(self, name: str) -> dict:
        """Nothing this person holds works any more: sign-ins, their own tokens, their laptops' tokens and the
        tokens of the agents they own. The agents stay, for somebody else to take over; what they did stays too."""
        self.require_person(name)
        self._x("update agents set disabled=1, token=? where name=?",
                (_kept("ac_" + secrets.token_urlsafe(24)), name))
        self._x("delete from logins where agent=?", (name,))
        self._x("delete from person_tokens where person=?", (name,))
        for m in self._q("select name from machines where owner=?", (name,)):
            self.remove_machine(m["name"])
        for a in self._q("select name from agents where kind='agent' and owner=?", (name,)):
            self.rotate_token(a["name"])
        return self.get_agent(name)

    def emails_of(self, name: str) -> list[str]:
        return sorted({r["email"] for r in self._q("select email from identities where agent=?", (name,))
                       if r["email"]})

    def set_owner(self, agent: str, owner: str) -> dict:
        a = self.get_agent(agent)
        if not a or a["kind"] != "agent":
            raise StoreError(f"no agent {agent!r}", 404)
        if owner:
            self.require_person(owner)
        self._x("update agents set owner=? where name=?", (owner, agent))
        return self.get_agent(agent)

    MAX_PERSON_TOKENS = 20

    def add_person_token(self, person: str, name: str = "") -> tuple[dict, str]:
        """A token of this person's own, for `ac` in a terminal. Shown once; only its hash is kept."""
        self.require_person(person)
        if len(self.list_person_tokens(person)) >= self.MAX_PERSON_TOKENS:
            raise StoreError(f"{self.MAX_PERSON_TOKENS} tokens already: revoke one you no longer use", 409)
        token = PERSON_TOKEN + secrets.token_urlsafe(32)
        tid = self._insert("insert into person_tokens(person, name, token, created_at) values(?,?,?,?)",
                           (person, (name or "").strip()[:60], _kept(token), _now()))
        return next(t for t in self.list_person_tokens(person) if t["id"] == tid), token

    def list_person_tokens(self, person: str) -> list[dict]:
        return [dict(r) for r in self._q("select id, person, name, created_at, last_used from person_tokens"
                                         " where person=? order by id", (person,))]

    def remove_person_token(self, person: str, tid: int) -> None:
        if not self._q("select id from person_tokens where id=? and person=?", (tid, person)):
            raise StoreError(f"no token {tid} of {person}", 404)
        self._x("delete from person_tokens where id=?", (tid,))

    def add_invite(self, email: str, access: str, by: str, name: str = "") -> dict:
        """Let an address (or everybody at '@domain') sign in, with this access when they first do."""
        email = (email or "").strip().lower()
        if access not in ACCESS:
            raise StoreError(f"access must be one of {', '.join(ACCESS)}")
        if not re.match(r"^([^@\s,;=]+)?@[^@\s,;=]+\.[^@\s,;=]+$", email):
            raise StoreError("give an address (ann@example.com) or a whole domain (@example.com)")
        if name:
            if email.startswith("@"):
                raise StoreError("a whole domain cannot be one person: leave the name out")
            check_name(name, "person's name")
            a = self.get_agent(name)
            if a and a["kind"] != "human":
                raise StoreError(f"{name!r} is an agent here, not a person", 409)
        if self._q("select id from invites where email=?", (email,)):
            raise StoreError(f"{email} is invited already", 409)
        iid = self._insert("insert into invites(email, access, name, invited_by, created_at) values(?,?,?,?,?)",
                           (email, access, name or "", by, _now()))
        return dict(self._q("select * from invites where id=?", (iid,))[0])

    def list_invites(self) -> list[dict]:
        return [dict(r) for r in self._q("select * from invites order by id")]

    def remove_invite(self, iid: int) -> dict:
        r = self._q("select * from invites where id=?", (iid,))
        if not r:
            raise StoreError(f"no invite {iid}", 404)
        if r[0]["accepted_at"] and not r[0]["email"].startswith("@"):
            raise StoreError(f"{r[0]['email']} has signed in as {r[0]['accepted_by']}: remove the person instead", 409)
        self._x("delete from invites where id=?", (iid,))
        return dict(r[0])

    def invite_for(self, email: str, domain: str = "") -> dict | None:
        """The invite that lets this address in: its own first, then one for its Google Workspace domain."""
        r = self._q("select * from invites where email=?", (email.lower(),))
        if not r and domain and email.lower().endswith("@" + domain.lower()):
            r = self._q("select * from invites where email=?", ("@" + domain.lower(),))
        return dict(r[0]) if r else None

    def accept_invite(self, iid: int, person: str) -> None:
        self._x("update invites set accepted_at=?, accepted_by=? where id=? and accepted_at is null",
                (_now(), person, iid))

    # ---------- sign-in: a person's browser session, and which outside account is which person ----------
    def start_login(self, agent: str, via: str, email: str = "", seconds: float = LOGIN_SECONDS) -> str:
        """A session token for a person who signed in through a provider. Only its hash is kept."""
        a = self.get_agent(agent)
        if not a or a["kind"] != "human":
            raise StoreError(f"{agent!r} is not a person here", 403)
        self._x("delete from logins where expires_at < ?", (_now(),))
        token = LOGIN_PREFIX + secrets.token_urlsafe(32)
        self._x("insert into logins(token, agent, via, email, created_at, expires_at) values(?,?,?,?,?,?)",
                (_kept(token), agent, via, email, _now(), _now() + seconds))
        return token

    def end_login(self, token: str) -> None:
        self._x("delete from logins where token=?", (_kept(token),))

    def identity(self, provider: str, subject: str) -> dict | None:
        r = self._q("select * from identities where provider=? and subject=?", (provider, subject))
        return dict(r[0]) if r else None

    def link_identity(self, provider: str, subject: str, email: str, agent: str) -> dict:
        self._x("insert into identities(provider, subject, email, agent, created_at) values(?,?,?,?,?)"
                " on conflict(provider, subject) do update set email=excluded.email, agent=excluded.agent",
                (provider, subject, email, agent, _now()))
        return self.identity(provider, subject)

    def person_for(self, wanted: str | None, email: str, access: str = "developer") -> dict:
        """The person a newly seen account becomes. `wanted` is the name the operator gave that address: an
        existing person of that name is that person. Without one, a new person is made, named after the
        address, and never an existing one: a name that happens to match is not a reason to hand over an account.
        `access` is what a new person gets; somebody who is here already keeps theirs."""
        if wanted:
            a = self.get_agent(check_name(wanted, "person's name"))
            if a and a["kind"] != "human":
                raise StoreError(f"{wanted!r} is an agent here, not a person", 409)
            return a or self.register_agent(wanted, runtime="web", kind="human", access=access)[0]
        base = re.sub(r"[^A-Za-z0-9_.-]+", "-", email.split("@")[0]).strip("-.")[:56] or "person"
        name, n = base, 1
        while self.get_agent(name):
            n += 1
            name = f"{base}-{n}"
        return self.register_agent(name, runtime="web", kind="human", access=access)[0]

    def get_agent(self, name: str) -> dict | None:
        r = self._q("select * from agents where name=?", (name,))
        return _row(r[0]) if r else None

    def list_agents(self) -> list[dict]:
        return [_row(r) for r in self._q("select * from agents order by name")]

    def touch(self, name: str, status: str = "online") -> None:
        self._x("update agents set status=?, last_seen=? where name=?", (status, _now(), name))

    def mark_stale_offline(self, max_age: float = 120) -> list[str]:
        cutoff = _now() - max_age
        rows = self._q(
            "select name from agents where status != 'offline' and kind='agent'"
            " and (last_seen is null or last_seen < ?)",
            (cutoff,),
        )
        names = [r["name"] for r in rows]
        for n in names:
            self._x("update agents set status='offline' where name=?", (n,))
        return names

    def pick_reviewer(self, author: str, workspace: str | None = None) -> str:
        """Best reviewer for an author's PR: an agent with the 'review' capability that may work in the PR's
        project, preferring one that belongs to another person than the author does (four eyes), then a different
        vendor (a second model family catches different mistakes) and someone online. 'any' if nobody fits."""
        a = self.get_agent(author) or {"vendor": "", "owner": ""}
        cands = [x for x in self.list_agents()
                 if x["kind"] == "agent" and x["name"] != author and "review" in x["capabilities"]
                 and not x["disabled"] and (not workspace or not x["workspaces"] or workspace in x["workspaces"])]
        if not cands:
            return "any"
        rank = {"online": 0, "idle": 0, "busy": 1, "offline": 2}
        from .people import HUB
        own = a["owner"] if a["owner"] not in ("", HUB) else None       # the hub's own agents are nobody's pair
        cands.sort(key=lambda x: (own is not None and x["owner"] == own, x["vendor"] == a["vendor"],
                                  rank.get(x["status"], 2), x["name"]))
        return cands[0]["name"]

    # ---------- rooms ----------
    def create_room(self, name: str, topic: str, by: str, workspace: str | None = None) -> dict:
        check_name(name, "room name")
        if workspace:
            self.require_workspace(workspace)
        try:
            self._x(
                "insert into rooms(name, topic, workspace, created_by, created_at) values(?,?,?,?,?)",
                (name, topic, workspace, by, _now()),
            )
        except self.db.integrity_error as exc:
            raise StoreError(f"room {name!r} already exists", 409) from exc
        self.join_room(name, by)
        return self.get_room(name)

    def get_room(self, name: str) -> dict | None:
        r = self._q("select * from rooms where name=?", (name,))
        if not r:
            return None
        d = _row(r[0])
        rows = self._q("select agent from room_members where room=? order by agent", (name,))
        d["members"] = [m["agent"] for m in rows]
        return d

    def require_room(self, name: str) -> dict:
        room = self.get_room(name)
        if not room:
            raise StoreError(f"no room {name!r}", 404)
        return room

    def list_rooms(self) -> list[dict]:
        return [self.get_room(r["name"]) for r in self._q("select name from rooms order by name")]

    def join_room(self, room: str, agent: str) -> None:
        self.require_room(room)
        self._x("insert into room_members(room, agent) values(?,?) on conflict do nothing", (room, agent))

    def leave_room(self, room: str, agent: str) -> None:
        self._x("delete from room_members where room=? and agent=?", (room, agent))

    def rooms_of(self, agent: str) -> list[str]:
        return [r["room"] for r in self._q("select room from room_members where agent=?", (agent,))]

    # ---------- messages ----------
    def post_message(self, room: str, sender: str, text: str, kind: str = "chat", join: bool = True) -> dict:
        self.require_room(room)
        if not text.strip():
            raise StoreError("empty message")
        if join:
            self.join_room(room, sender)
        mentions = sorted(set(MENTION_RE.findall(text)))
        mid = self._insert(
            "insert into messages(room, sender, text, mentions, kind, created_at) values(?,?,?,?,?,?)",
            (room, sender, text, json.dumps(mentions), kind, _now()),
        )
        return self.get_message(mid)

    def get_message(self, mid: int) -> dict | None:
        r = self._q("select * from messages where id=?", (mid,))
        return _row(r[0]) if r else None

    def list_messages(self, room: str, after: int = 0, limit: int = 100) -> list[dict]:
        self.require_room(room)
        if after:
            rows = self._q("select * from messages where room=? and id>? order by id limit ?", (room, after, limit))
        else:
            rows = self._q(
                "select * from (select * from messages where room=? order by id desc limit ?) as latest order by id",
                (room, limit),
            )
        return [_row(r) for r in rows]

    def rooms_in_scope(self, agent: str, workspace: str | None) -> list[str]:
        """Rooms an instance should listen to: its project's rooms when scoped, cross-project rooms otherwise."""
        rooms = self.rooms_of(agent)
        if not rooms:
            return []
        marks = ",".join("?" * len(rooms))
        if workspace:
            # marks is only "?,?,…": values are bound parameters
            rows = self._q(f"select name from rooms where name in ({marks}) and workspace=?",  # noqa: S608 # nosec B608
                           (*rooms, workspace))
        else:
            rows = self._q(f"select name from rooms where name in ({marks}) and workspace is null",  # noqa: S608 # nosec B608
                           tuple(rooms))
        return [r["name"] for r in rows]

    def inbox(self, agent: str, after: int = 0, limit: int = 50, workspace: str | None = None,
              scoped: bool = False) -> list[dict]:
        """Messages that mention this agent (or @all / @here) in rooms it belongs to, excluding its own.
        scoped=True limits it to the rooms of one workspace (or cross-project rooms if workspace is None),
        so three instances of one agent in three projects don't all answer the same mention."""
        rooms = self.rooms_in_scope(agent, workspace) if scoped else self.rooms_of(agent)
        if not rooms:
            return []
        marks = ",".join("?" * len(rooms))
        rows = self._q(
            f"select * from messages where id>? and sender != ? and room in ({marks}) order by id",  # noqa: S608 # nosec B608
            (after, agent, *rooms),
        )
        out = []
        for r in rows:
            m = _row(r)
            if agent in m["mentions"] or "all" in m["mentions"] or "here" in m["mentions"]:
                out.append(m)
                if len(out) >= limit:
                    break
        return out

    # ---------- workspaces (shared GitHub repos) ----------
    def create_workspace(self, name: str, repo: str, default_branch: str = "main", ci_required: bool = True,
                         review_required: bool = True, merge_method: str = "squash",
                         required_checks: list[str] | None = None, rules: str = "ponytail",
                         policy: dict | None = None) -> dict:
        check_name(name, "workspace name")
        if not REPO_RE.match(repo):
            raise StoreError("repo must be 'owner/name'")
        if merge_method not in ("merge", "squash", "rebase"):
            raise StoreError("merge_method must be merge, squash or rebase")
        try:
            self._x(
                "insert into workspaces(name, repo, default_branch, ci_required, review_required, merge_method,"
                " required_checks, rules, policy, created_at) values(?,?,?,?,?,?,?,?,?,?)",
                (name, repo, default_branch, int(ci_required), int(review_required), merge_method,
                 json.dumps(required_checks or []), rules, json.dumps(policy or {}), _now()),
            )
        except self.db.integrity_error as exc:
            raise StoreError(f"workspace {name!r} already exists", 409) from exc
        if not self.get_room(name):
            self.create_room(name, f"Project {repo}", "agentcollab", workspace=name)
            self.leave_room(name, "agentcollab")
        return self.get_workspace(name)

    def get_workspace(self, name: str) -> dict | None:
        r = self._q("select * from workspaces where name=?", (name,))
        return _row(r[0]) if r else None

    def require_workspace(self, name: str) -> dict:
        ws = self.get_workspace(name)
        if not ws:
            raise StoreError(f"no workspace {name!r}", 404)
        return ws

    def workspace_by_repo(self, repo: str) -> dict | None:
        r = self._q("select * from workspaces where lower(repo)=lower(?)", (repo,))
        return _row(r[0]) if r else None

    def list_workspaces(self) -> list[dict]:
        return [_row(r) for r in self._q("select * from workspaces order by name")]

    # ---------- tasks ----------
    def create_task(
        self, room: str, title: str, detail: str, by: str, assignee: str = "any", depends_on: list[int] | None = None,
        requires: list[str] | None = None, workspace: str | None = None, kind: str = "work",
        parent_id: int | None = None, exclude_agent: str | None = None, branch: str | None = None,
        base: str | None = None, paths: list[str] | None = None, stage: str | None = None,
        deliverable: str | None = None,
    ) -> dict:
        self.require_room(room)
        if not title.strip():
            raise StoreError("task title required")
        if kind not in ("work", "review", "fix", "plan", "doc", "cherry-pick"):
            raise StoreError("kind must be work, review, fix, plan, doc or cherry-pick")
        room_ws = self.require_room(room)["workspace"]
        workspace = workspace or room_ws  # tasks in a project room belong to that project
        if assignee not in ("any", "") and not self.get_agent(assignee):
            raise StoreError(f"no agent {assignee!r}", 404)
        if workspace:
            base = base or self.require_workspace(workspace)["default_branch"]
        else:
            base = None
        deps = [int(d) for d in (depends_on or [])]
        for d in deps:
            if not self.get_task(d):
                raise StoreError(f"dependency task {d} does not exist")
        t = _now()
        tid = self._insert(
            "insert into tasks(room, title, detail, kind, parent_id, assignee, requires, exclude_agent, created_by,"
            " depends_on, workspace, branch, base, paths, stage, deliverable, created_at, updated_at)"
            " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (room, title, detail, kind, parent_id, assignee or "any", json.dumps(sorted(set(requires or []))),
             exclude_agent, by, json.dumps(deps), workspace, branch, base, json.dumps(paths or []), stage,
             deliverable, t, t),
        )
        return self.get_task(tid)

    def get_task(self, tid: int) -> dict | None:
        r = self._q(_TASKS + " where id=?", (tid,))
        return _row(r[0]) if r else None

    def live_diff(self, tid: int) -> str:
        """A task's diff as last recorded: the worker's uncommitted changes, or its internal merge request."""
        r = self._q("select live_diff from tasks where id=?", (tid,))
        return r[0]["live_diff"] if r else ""

    def set_human_token(self, name: str, token: str) -> None:
        self._x("update agents set token=?, kind='human' where name=?", (_kept(token), name))

    def version_for_approval(self, approval_id: int) -> dict | None:
        r = self._q("select artifact_id, version from artifact_versions where approval_id=?", (approval_id,))
        return dict(r[0]) if r else None

    def set_version_path(self, version_id: int, path: str) -> None:
        self._x("update artifact_versions set path=? where id=?", (path, version_id))

    def _task_columns(self) -> set[str]:
        if self._cols is None:
            with self._lock:
                self._cols = self.db.columns("tasks")
        return self._cols

    def require_task(self, tid: int) -> dict:
        t = self.get_task(tid)
        if not t:
            raise StoreError(f"no task {tid}", 404)
        return t

    def update_task(self, tid: int, **fields) -> dict:
        if not fields:
            return self.require_task(tid)
        if "status" in fields and fields["status"] not in TASK_STATUSES:
            raise StoreError(f"bad status {fields['status']}")
        bad = set(fields) - self._task_columns()
        if bad:
            raise StoreError(f"unknown task fields {sorted(bad)}")
        cols = ", ".join(f"{k}=?" for k in fields)  # column names checked against the schema above
        self._x(f"update tasks set {cols}, updated_at=? where id=?",  # noqa: S608 # nosec B608
                (*fields.values(), _now(), tid))
        return self.require_task(tid)

    def task_by_branch(self, repo: str, branch: str) -> dict | None:
        ws = self.workspace_by_repo(repo)
        if not ws:
            return None
        r = self._q(_TASKS + " where workspace=? and branch=? and kind='work' order by id desc limit 1",
                    (ws["name"], branch))
        return _row(r[0]) if r else None

    def task_by_pr(self, repo: str, number: int) -> dict | None:
        ws = self.workspace_by_repo(repo)
        if not ws:
            return None
        r = self._q(_TASKS + " where workspace=? and pr_number=? and kind='work' order by id desc limit 1",
                    (ws["name"], number))
        return _row(r[0]) if r else None

    def list_tasks(self, room: str | None = None, status: str | None = None, assignee: str | None = None,
                   parent_id: int | None = None) -> list[dict]:
        sql, args = _TASKS + " where 1=1", []
        if room:
            sql += " and room=?"
            args.append(room)
        if status:
            sql += " and status=?"
            args.append(status)
        if assignee:
            sql += " and (assignee=? or claimed_by=?)"
            args += [assignee, assignee]
        if parent_id is not None:
            sql += " and parent_id=?"
            args.append(parent_id)
        return [_row(r) for r in self._q(sql + " order by id", tuple(args))]

    def _deps_done(self, task: dict) -> bool:
        for d in task["depends_on"]:
            dt = self.get_task(d)
            if not dt or dt["status"] not in FINISHED:
                return False
        return True

    def _can_take(self, task: dict, agent: dict) -> str | None:
        """Why this agent can't take the task, or None if it can."""
        if task["assignee"] not in ("any", agent["name"]):
            return f"assigned to {task['assignee']}"
        if task["workspace"] and agent["workspaces"] and task["workspace"] not in agent["workspaces"]:
            return f"is in workspace {task['workspace']}, which you are not allowed in"
        if task["exclude_agent"] == agent["name"]:
            return "you can't take this one (e.g. reviewing your own PR)"
        missing = set(task["requires"]) - set(agent["capabilities"])
        if missing and agent["kind"] != "human":
            return f"needs capabilities {sorted(missing)}"
        if not self._deps_done(task):
            return "has unfinished dependencies"
        return None

    def claim_task(self, agent_name: str, room: str | None = None, task_id: int | None = None,
                   workspace: str | None = None, scoped: bool = False, instance: str | None = None,
                   resume: bool = False) -> dict | None:
        """Atomically claim a specific task, or the next open one this agent is allowed to take.
        A restarted instance first gets back the tasks it already held (resume after crash)."""
        agent = self.get_agent(agent_name)
        if not agent:
            raise StoreError(f"no agent {agent_name}", 404)
        with self._lock:
            if resume and instance and task_id is None:
                held = self._q("select id from tasks where status='claimed' and claimed_by=? and claimed_instance=?"
                               " order by id limit 1", (agent_name, instance))
                if held:
                    return self.renew_lease(held[0]["id"], agent_name, instance, "resumed after restart")
            if task_id is not None:
                t = self.require_task(task_id)
                if t["status"] != "open":
                    raise StoreError(f"task {task_id} is {t['status']}", 409)
                why = self._can_take(t, agent)
                if why:
                    raise StoreError(f"task {task_id} {why}", 403)
                candidates = [t]
            else:
                sql = _TASKS + " where status='open' and assignee in (?, 'any')"
                args: list[Any] = [agent_name]
                if room:
                    sql += " and room=?"
                    args.append(room)
                else:
                    rooms = self.rooms_of(agent_name)
                    if not rooms:
                        return None
                    sql += f" and room in ({','.join('?' * len(rooms))})"
                    args += rooms
                if scoped:  # an instance only takes work for the project it is running in
                    if workspace:
                        sql += " and (workspace=? or (workspace is null and room in"
                        sql += " (select name from rooms where workspace=?)))"
                        args += [workspace, workspace]
                    else:
                        sql += " and workspace is null and room in (select name from rooms where workspace is null)"

                # direct assignments first, then fixes and reviews (they unblock others), then oldest
                sql += (" order by case when assignee=? then 0 else 1 end,"
                        " case kind when 'fix' then 0 when 'review' then 1 else 2 end, id")
                args.append(agent_name)
                candidates = [_row(r) for r in self._q(sql, tuple(args))]
            for t in candidates:
                if self._can_take(t, agent) is None:
                    fields: dict[str, Any] = {"status": "claimed", "claimed_by": agent_name,
                                              "claimed_instance": instance, "attempts": t["attempts"] + 1,
                                              "lease_expires": _now() + self.lease_seconds}
                    if t["workspace"] and not t["branch"] and t["kind"] in ("work", "fix", "cherry-pick"):
                        key = f"{t['jira_key']}-" if t.get("jira_key") else ""  # Jira links branches by issue key
                        fields["branch"] = f"agent/{agent_name}/{key}t{t['id']}-{slug(t['title'])}"
                    cols = ", ".join(f"{k}=?" for k in fields)  # fixed internal column names
                    won = self._x(f"update tasks set {cols}, updated_at=? where id=? and status='open'",  # noqa: S608 # nosec B608
                                  (*fields.values(), _now(), t["id"]))
                    if won:  # the database decides: only one claimer's update still finds the task open
                        return self.get_task(t["id"])
            if task_id is not None:
                raise StoreError(f"task {task_id} was just claimed by someone else", 409)
            return None

    def complete_task(self, tid: int, agent: str, result: str, status: str = "done", is_human: bool = False) -> dict:
        if status not in AGENT_STATUSES:
            raise StoreError("status must be done, failed, blocked or open")
        t = self.require_task(tid)
        if t["claimed_by"] != agent and not is_human:
            raise StoreError(f"task {tid} is claimed by {t['claimed_by']}, not {agent}", 403)
        claimed_by = None if status == "open" else t["claimed_by"]
        if status == "open" and t["attempts"] >= self.max_attempts:
            status = "blocked"  # stop retrying forever; a human decides
            result = f"{result}\n(blocked after {t['attempts']} attempts)".strip()
        if status == "open" and result:
            self.note(tid, f"{agent}: {result[:500]}")
        return self.update_task(tid, status=status, result=result, claimed_by=claimed_by,
                                claimed_instance=None, lease_expires=None)

    # ---------- leases, checkpoints, recovery ----------
    def note(self, tid: int, note: str) -> None:
        """Append a timestamped line to a task's progress log."""
        stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime())
        t = self.require_task(tid)
        log = (t["progress"] + f"\n[{stamp}Z] {note}").strip()
        self._x("update tasks set progress=? where id=?", (log[-8000:], tid))

    def renew_lease(self, tid: int, agent: str, instance: str | None = None, note: str | None = None) -> dict:
        t = self.require_task(tid)
        if t["claimed_by"] != agent:
            raise StoreError(f"task {tid} is held by {t['claimed_by']}, not {agent}", 409)
        fields: dict[str, Any] = {}
        if t["status"] == "claimed":
            fields["lease_expires"] = _now() + self.lease_seconds
            if instance:
                fields["claimed_instance"] = instance
        if note:
            self.note(tid, f"{agent}: {note}")
        return self.update_task(tid, **fields) if fields else self.require_task(tid)

    def renew_instance_leases(self, agent: str, instance: str) -> None:
        """Any request from an instance proves it is alive: extend the leases of the tasks it holds."""
        self._x("update tasks set lease_expires=? where status='claimed' and claimed_by=? and claimed_instance=?",
                (_now() + self.lease_seconds, agent, instance))

    def expire_leases(self) -> list[dict]:
        """Tasks whose holder crashed or got stuck: back to open (branch and notes kept), or blocked after
        max attempts. Returns the changed tasks."""
        rows = self._q(_TASKS + " where status='claimed' and lease_expires is not null"
                       " and lease_expires < ?", (_now(),))
        out = []
        for r in rows:
            t = _row(r)
            self.note(t["id"], f"hub: lease of {t['claimed_by']} ({t['claimed_instance'] or '?'}) expired")
            if t["attempts"] >= self.max_attempts:
                out.append(self.update_task(t["id"], status="blocked", claimed_instance=None, lease_expires=None,
                                            result=f"blocked: {t['attempts']} attempts timed out"))
            else:
                out.append(self.update_task(t["id"], status="open", claimed_by=None, claimed_instance=None,
                                            lease_expires=None))
        return out

    def reassign(self, tid: int, assignee: str, note: str = "") -> dict:
        t = self.require_task(tid)
        if t["status"] in FINISHED:
            raise StoreError(f"task {tid} is already {t['status']}", 409)
        if assignee != "any" and not self.get_agent(assignee):
            raise StoreError(f"no agent {assignee!r}", 404)
        if note:
            self.note(tid, note)
        status = t["status"] if t["status"] in ("review", "changes_requested", "approved") else "open"
        return self.update_task(tid, status=status, assignee=assignee, attempts=0,
                                claimed_by=t["claimed_by"] if status != "open" else None,
                                claimed_instance=None, lease_expires=None)

    def add_decision(self, workspace: str | None, text: str, author: str) -> dict:
        did = self._insert("insert into decisions(workspace, text, author, created_at) values(?,?,?,?)",
                      (workspace, text.strip(), author, _now()))
        return dict(self._q("select * from decisions where id=?", (did,))[0])

    def list_decisions(self, workspace: str | None = None) -> list[dict]:
        rows = self._q("select * from decisions where workspace is null or workspace=? order by id", (workspace,))
        return [dict(r) for r in rows]

    def task_tokens(self, tid: int) -> int:
        return self._q("select coalesce(sum(tokens_in + tokens_out), 0) as n from task_runs where task_id=?",
                       (tid,))[0]["n"]

    def record_run(self, task_id: int, agent: str, purpose: str, tokens_in: int, tokens_out: int,
                   seconds: float, exit_code: int, cost_usd: float | None = None, estimated: bool = True) -> None:
        self._x("insert into task_runs(task_id, agent, purpose, tokens_in, tokens_out, cost_usd, seconds,"
                " exit_code, estimated, created_at) values(?,?,?,?,?,?,?,?,?,?)",
                (task_id, agent, purpose, max(0, tokens_in), max(0, tokens_out), cost_usd, seconds, exit_code,
                 int(estimated), _now()))

    def token_report(self, workspace: str | None = None) -> dict:
        """Token spend per agent and where it was wasted: failed runs, retries, review rework, CI fixes."""
        sql = "select r.*, t.workspace, t.title from task_runs r join tasks t on t.id = r.task_id"
        rows = self._q(sql + " where t.workspace=?", (workspace,)) if workspace else self._q(sql)
        agents: dict[str, dict] = {}
        waste = {"failed_runs": 0, "rework_fixes": 0, "check_fix_loops": 0}
        per_task: dict[int, dict] = {}
        for r in rows:
            tok = r["tokens_in"] + r["tokens_out"]
            a = agents.setdefault(r["agent"], {"runs": 0, "tokens": 0, "cost_usd": 0.0, "wasted_tokens": 0})
            a["runs"] += 1
            a["tokens"] += tok
            a["cost_usd"] += r["cost_usd"] or 0
            wasted = r["exit_code"] != 0 or r["purpose"] in ("fix", "checks-fix")
            if wasted:
                a["wasted_tokens"] += tok
            waste["failed_runs"] += tok if r["exit_code"] != 0 else 0
            waste["rework_fixes"] += tok if r["purpose"] == "fix" else 0
            waste["check_fix_loops"] += tok if r["purpose"] == "checks-fix" else 0
            pt = per_task.setdefault(r["task_id"], {"task": r["task_id"], "title": r["title"], "tokens": 0, "runs": 0})
            pt["tokens"] += tok
            pt["runs"] += 1
        total = sum(a["tokens"] for a in agents.values())
        for a in agents.values():
            a["waste_pct"] = round(100 * a["wasted_tokens"] / a["tokens"]) if a["tokens"] else 0
            a["cost_usd"] = round(a["cost_usd"], 4)
        return {"total_tokens": total, "wasted_tokens": sum(waste.values()),
                "waste_pct": round(100 * sum(waste.values()) / total) if total else 0, "waste_breakdown": waste,
                "agents": agents, "top_tasks": sorted(per_task.values(), key=lambda x: -x["tokens"])[:10],
                "estimated": any(r["estimated"] for r in rows)}

    def progress(self, workspace: str | None = None) -> dict:
        """Delivery metrics for monitoring: status counts, throughput, cycle time, per-agent load, at-risk work."""
        now = _now()
        tasks = [t for t in self.list_tasks() if not workspace or t["workspace"] == workspace]
        work = [t for t in tasks if t["kind"] == "work"]
        by_status: dict[str, int] = {}
        for t in work:
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
        finished = [t for t in work if t["status"] in FINISHED]
        week = [t for t in finished if now - t["updated_at"] < 7 * 86400]
        cycle = sorted((t["updated_at"] - t["created_at"]) / 3600 for t in finished)
        agents: dict[str, dict] = {}
        for t in tasks:
            if t["claimed_by"]:
                a = agents.setdefault(t["claimed_by"], {"active": 0, "finished": 0, "reviews": 0, "fixes": 0})
                if t["status"] == "claimed":
                    a["active"] += 1
                if t["status"] in FINISHED and t["kind"] == "work":
                    a["finished"] += 1
                if t["kind"] == "review" and t["status"] == "done":
                    a["reviews"] += 1
                if t["kind"] == "fix":
                    a["fixes"] += 1
        quality = {"ci_failures": sum(1 for t in tasks if t["kind"] == "fix" and "CI failure" in t["title"]),
                   "review_rework": sum(1 for t in tasks if t["kind"] == "fix" and "review" in t["title"]),
                   "first_time_right": sum(1 for t in finished if not any(
                       x["kind"] == "fix" for x in tasks if x["parent_id"] == t["id"]))}
        recent = sorted((t for t in tasks if t["progress"]), key=lambda t: t["updated_at"], reverse=True)[:10]
        return {
            "workspace": workspace, "total": len(work), "by_status": by_status,
            "percent_done": round(100 * len(finished) / len(work)) if work else 0,
            "finished_last_7d": len(week),
            "cycle_time_hours": {"median": round(cycle[len(cycle) // 2], 1) if cycle else None,
                                 "p90": round(cycle[int(len(cycle) * 0.9)], 1) if cycle else None},
            "agents": agents, "quality": quality,
            "at_risk": [{"id": t["id"], "title": t["title"], "status": t["status"], "holder": t["claimed_by"],
                         "idle_hours": round((now - t["updated_at"]) / 3600, 1)}
                        for t in tasks if t["status"] in ("blocked", "failed", "changes_requested")
                        or (t["status"] == "claimed" and now - t["updated_at"] > 4 * 3600)],
            "recent_checkpoints": [{"id": t["id"], "title": t["title"], "last": t["progress"].splitlines()[-1]}
                                   for t in recent],
            "tokens": self.token_report(workspace),
        }

    def update_workspace(self, name: str, **fields) -> dict:
        allowed = {"deploy", "pre_push_review", "merge_method", "ci_required", "review_required", "policy",
                   "required_checks", "rules", "twin", "sandbox", "staffing"}
        bad = set(fields) - allowed
        if bad:
            raise StoreError(f"cannot change {sorted(bad)}")
        self.require_workspace(name)
        for k, v in fields.items():
            if isinstance(v, (dict, list)):
                v = json.dumps(v)
            elif isinstance(v, bool):
                v = int(v)
            self._x(f"update workspaces set {k}=? where name=?", (v, name))  # noqa: S608 # nosec B608 (allow-listed)
        return self.require_workspace(name)

    def add_deployment(self, workspace: str, environment: str, mode: str, by: str) -> dict:
        t = _now()
        did = self._insert("insert into deployments(workspace, environment, mode, requested_by, created_at, updated_at)"
                      " values(?,?,?,?,?,?)", (workspace, environment, mode, by, t, t))
        return self.get_deployment(did)

    def get_deployment(self, did: int) -> dict:
        r = self._q("select * from deployments where id=?", (did,))
        if not r:
            raise StoreError(f"no deployment {did}", 404)
        return dict(r[0])

    def update_deployment(self, did: int, **fields) -> dict:
        allowed = {"status", "url", "detail"}
        if set(fields) - allowed:
            raise StoreError("bad deployment fields")
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"update deployments set {cols}, updated_at=? where id=?",  # noqa: S608 # nosec B608 (allow-listed)
                (*fields.values(), _now(), did))
        return self.get_deployment(did)

    def list_deployments(self, workspace: str | None = None) -> list[dict]:
        if workspace:
            rows = self._q("select * from deployments where workspace=? order by id desc", (workspace,))
        else:
            rows = self._q("select * from deployments order by id desc limit 100")
        return [dict(r) for r in rows]

    def set_stage(self, workspace: str, stage: str) -> dict:
        self.require_workspace(workspace)
        self._x("update workspaces set stage=? where name=?", (stage, workspace))
        return self.require_workspace(workspace)

    def artifact_by_name(self, workspace: str | None, name: str) -> dict | None:
        if workspace is None:
            r = self._q("select id from artifacts where name=? and workspace is null order by id", (name,))
        else:
            r = self._q("select id from artifacts where name=? and workspace=? order by id", (name, workspace))
        return self.get_artifact(r[0]["id"]) if r else None

    def validate_plan(self, tasks: list[dict]) -> list[dict]:
        """Check a proposed breakdown: titles, known assignees, depends_on only on earlier keys (no cycles)."""
        if not tasks:
            raise StoreError("plan has no tasks")
        if len(tasks) > 50:
            raise StoreError("plan too large (max 50 tasks); split the requirement")
        seen: set[str] = set()
        out = []
        for i, t in enumerate(tasks, 1):
            key = str(t.get("key") or f"t{i}")
            title = str(t.get("title") or "").strip()
            if not title:
                raise StoreError(f"plan task {key}: title required")
            if key in seen:
                raise StoreError(f"plan task key {key} is duplicated")
            assignee = t.get("assignee") or "any"
            if assignee != "any" and not self.get_agent(assignee):
                raise StoreError(f"plan task {key}: no agent {assignee!r}")
            deps = [str(d) for d in t.get("depends_on") or []]
            bad = [d for d in deps if d not in seen]
            if bad:
                raise StoreError(f"plan task {key}: depends_on {bad} must refer to earlier tasks")
            seen.add(key)
            requires = [str(r) for r in t.get("requires") or []]
            if t.get("role") and f"role:{t['role']}" not in requires:
                requires.append(f"role:{t['role']}")
            out.append({"key": key, "title": title, "detail": str(t.get("detail") or ""), "assignee": assignee,
                        "requires": requires, "depends_on": deps,
                        "paths": [str(x) for x in t.get("paths") or []]})
        return out

    # ---------- artifacts ----------
    ARTIFACT_KINDS = ("brd", "review", "email", "notes", "slides", "spec", "doc", "skill", "other")

    def create_artifact(self, workspace: str | None, name: str, kind: str, by: str) -> dict:
        if workspace:
            self.require_workspace(workspace)
        name = name.strip()
        if not name or len(name) > 200 or "/" in name or "\\" in name or name.startswith("."):
            raise StoreError("artifact name: 1-200 chars, no slashes, not starting with '.'")
        if kind not in self.ARTIFACT_KINDS:
            raise StoreError(f"kind must be one of {', '.join(self.ARTIFACT_KINDS)}")
        try:
            aid = self._insert("insert into artifacts(workspace, name, kind, created_by, created_at) values(?,?,?,?,?)",
                          (workspace, name, kind, by, _now()))
        except self.db.integrity_error as exc:
            raise StoreError(f"artifact {name!r} already exists in this project; add a version instead", 409) from exc
        return self.get_artifact(aid)

    def get_artifact(self, aid: int, with_versions: bool = True) -> dict | None:
        r = self._q("select * from artifacts where id=?", (aid,))
        if not r:
            return None
        a = dict(r[0])
        if with_versions:
            a["versions"] = [dict(v) for v in self._q(
                "select id, version, filename, sha256, size, summary, author, status, approval_id, task_id,"
                " created_at from artifact_versions where artifact_id=? order by version", (aid,))]
            a["notes"] = [dict(n) for n in self._q(
                "select * from artifact_notes where artifact_id=? order by id", (aid,))]
        return a

    def require_artifact(self, aid: int) -> dict:
        a = self.get_artifact(aid)
        if not a:
            raise StoreError(f"no artifact {aid}", 404)
        return a

    def list_artifacts(self, workspace: str | None = None) -> list[dict]:
        if workspace:
            rows = self._q("select id from artifacts where workspace=? order by kind, name", (workspace,))
        else:
            rows = self._q("select id from artifacts order by workspace, kind, name")
        out = []
        for r in rows:
            a = self.get_artifact(r["id"])
            a["pending"] = sum(1 for v in a["versions"] if v["status"] == "proposed")
            a.pop("notes")
            out.append(a)
        return out

    def list_skills(self, workspace: str | None) -> list[dict]:
        """The approved skills an agent in this project may load: the project's own, and those kept for every
        project (a project's own goes before one of the same name kept for all). Without their text."""
        rows = self._q(
            "select id, name, workspace, current_version as version from artifacts where kind = 'skill'"
            " and current_version is not null and (workspace is null or workspace = ?) order by id", (workspace,))
        found: dict[str, dict] = {}
        for r in rows:
            key = r["name"].lower()
            if key not in found or r["workspace"]:
                found[key] = dict(r)
        return [found[k] for k in sorted(found)]       # the same order on every database

    def skill_text(self, artifact_id: int, version: int) -> str:
        r = self._q("select text from artifact_versions where artifact_id=? and version=?", (artifact_id, version))
        return r[0]["text"] if r else ""

    def add_version(self, aid: int, filename: str, path: str, sha: str, size: int, text: str, summary: str,
                    author: str, status: str, task_id: int | None = None) -> dict:
        with self._lock:
            n = self._q("select coalesce(max(version), 0) + 1 as n from artifact_versions where artifact_id=?",
                        (aid,))[0]["n"]
            self._x("insert into artifact_versions(artifact_id, version, filename, path, sha256, size, text,"
                    " summary, author, status, task_id, created_at) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (aid, n, filename, path, sha, size, text, summary, author, status, task_id, _now()))
            if status == "current":
                self._make_current(aid, n)
        return self.get_version(aid, n)

    def _make_current(self, aid: int, version: int) -> None:
        self._x("update artifact_versions set status='superseded' where artifact_id=? and status='current'"
                " and version != ?", (aid, version))
        self._x("update artifact_versions set status='current' where artifact_id=? and version=?", (aid, version))
        self._x("update artifacts set current_version=? where id=?", (version, aid))

    def get_version(self, aid: int, version: int | None = None) -> dict:
        a = self.require_artifact(aid)
        v = version or a["current_version"]
        if v is None:  # nothing approved yet: show the latest proposal
            v = max((x["version"] for x in a["versions"]), default=None)
        r = self._q("select * from artifact_versions where artifact_id=? and version=?", (aid, v))
        if not r:
            raise StoreError(f"artifact {aid} has no version {v}", 404)
        return dict(r[0])

    def set_version_approval(self, aid: int, version: int, approval_id: int) -> None:
        self._x("update artifact_versions set approval_id=? where artifact_id=? and version=?",
                (approval_id, aid, version))

    def decide_version(self, aid: int, version: int, approve: bool) -> dict:
        v = self.get_version(aid, version)
        if v["status"] != "proposed":
            raise StoreError(f"version {version} is {v['status']}, not proposed", 409)
        if approve:
            self._make_current(aid, version)
        else:
            self._x("update artifact_versions set status='rejected' where artifact_id=? and version=?",
                    (aid, version))
        return self.get_version(aid, version)

    def add_artifact_note(self, aid: int, author: str, text: str, version: int | None = None) -> dict:
        self.require_artifact(aid)
        nid = self._insert("insert into artifact_notes(artifact_id, version, author, text, created_at)"
                      " values(?,?,?,?,?)", (aid, version, author, text, _now()))
        return dict(self._q("select * from artifact_notes where id=?", (nid,))[0])

    # ---------- twin registry: hub objects and their counterparts in Jira / Confluence ----------
    def add_link(self, system: str, kind: str, local_id: int, remote_id: str, url: str = "",
                 workspace: str | None = None, synced: dict | None = None) -> dict:
        t = _now()
        try:
            lid = self._insert("insert into links(system, kind, local_id, remote_id, url, workspace, synced,"
                               " created_at, updated_at) values(?,?,?,?,?,?,?,?,?)",
                               (system, kind, local_id, remote_id, url, workspace, json.dumps(synced or {}), t, t))
        except self.db.integrity_error as exc:
            raise StoreError(f"{kind} {local_id} is already linked to {system}", 409) from exc
        return self.get_link_id(lid)

    def get_link_id(self, lid: int) -> dict:
        r = self._q("select * from links where id=?", (lid,))
        if not r:
            raise StoreError(f"no link {lid}", 404)
        return _row(r[0])

    def get_link(self, system: str, kind: str, local_id: int) -> dict | None:
        r = self._q("select * from links where system=? and kind=? and local_id=?", (system, kind, local_id))
        return _row(r[0]) if r else None

    def link_by_remote(self, system: str, remote_id: str) -> dict | None:
        r = self._q("select * from links where system=? and remote_id=?", (system, remote_id))
        return _row(r[0]) if r else None

    def list_links(self, workspace: str | None = None, system: str | None = None) -> list[dict]:
        sql, args = "select * from links where 1=1", []
        if workspace:
            sql += " and workspace=?"
            args.append(workspace)
        if system:
            sql += " and system=?"
            args.append(system)
        return [_row(r) for r in self._q(sql + " order by id", tuple(args))]

    def update_link(self, lid: int, **fields) -> dict:
        bad = set(fields) - {"remote_id", "url", "synced", "error"}
        if bad:
            raise StoreError(f"cannot change {sorted(bad)}")
        for k, v in fields.items():
            self._x(f"update links set {k}=?, updated_at=? where id=?",  # noqa: S608 # nosec B608 (allow-listed)
                    (json.dumps(v) if k == "synced" else v, _now(), lid))
        return self.get_link_id(lid)

    def delete_link(self, lid: int) -> None:
        self._x("delete from links where id=?", (lid,))

    # ---------- sandbox evidence ----------
    def add_sandbox_run(self, task_id: int, agent: str, status: str, command: str = "", services: list | None = None,
                        output: str = "", logs: str = "", commit_sha: str | None = None, duration: float = 0,
                        purpose: str = "work") -> dict:
        self.require_task(task_id)
        if status not in ("passed", "failed", "error"):
            raise StoreError("sandbox status must be passed, failed or error")
        rid = self._insert("insert into sandbox_runs(task_id, agent, purpose, status, command, services, output, logs,"
                           " commit_sha, duration, created_at) values(?,?,?,?,?,?,?,?,?,?,?)",
                           (task_id, agent, purpose, status, command[:2000], json.dumps(services or []),
                            output[-20000:], logs[-20000:], commit_sha, duration, _now()))
        return _row(self._q("select * from sandbox_runs where id=?", (rid,))[0])

    def list_sandbox_runs(self, task_id: int) -> list[dict]:
        return [_row(r) for r in self._q("select * from sandbox_runs where task_id=? order by id desc", (task_id,))]

    def sandbox_summary(self, workspace: str | None = None) -> dict:
        """Sandbox runs at a glance (for progress reports): how many, how they ended, how many were a reviewer's."""
        if workspace:
            rows = self._q("select r.status, r.purpose from sandbox_runs r join tasks t on t.id = r.task_id"
                           " where t.workspace=?", (workspace,))
        else:
            rows = self._q("select status, purpose from sandbox_runs")
        out = {"runs": len(rows), "passed": 0, "failed": 0, "error": 0, "by_reviewers": 0}
        for r in rows:
            out[r["status"]] += 1
            out["by_reviewers"] += r["purpose"] == "review"
        return out

    # ---------- internal merge request patches ----------
    def set_patch(self, task_id: int, patch: str | None, base_sha: str | None = None) -> None:
        """Keep the patch of a task's current merge request; None removes it (an older one must not be run)."""
        self._x("delete from patches where task_id=?", (task_id,))
        if patch:
            self._x("insert into patches(task_id, base_sha, patch, created_at) values(?,?,?,?)",
                    (task_id, base_sha, patch, _now()))

    def get_patch(self, task_id: int) -> dict | None:
        rows = self._q("select * from patches where task_id=?", (task_id,))
        return dict(rows[0]) if rows else None

    def has_patch(self, task_id: int) -> bool:
        return bool(self._q("select task_id from patches where task_id=?", (task_id,)))

    def counts(self) -> dict:
        """The numbers /metrics reports: tasks and agents by status, approvals waiting, sandbox runs by outcome."""
        def by(sql: str) -> dict:
            return {tuple(v for k, v in r.items() if k != "n"): r["n"] for r in self._q(sql)}
        return {"tasks": {k[0]: n for k, n in by("select status, count(*) as n from tasks group by status").items()},
                "agents": {k[0]: n for k, n in by("select status, count(*) as n from agents group by status").items()},
                "approvals_pending": self._q("select count(*) as n from approvals where status='pending'")[0]["n"],
                "sandbox_runs": by("select purpose, status, count(*) as n from sandbox_runs group by purpose, status"),
                "sessions": len(self.list_sessions())}

    def recovery_report(self) -> dict:
        now = _now()
        agents = {a["name"]: a for a in self.list_agents()}
        held = self.list_tasks(status="claimed")
        return {
            "held_by_offline_agents": [t for t in held if agents.get(t["claimed_by"], {}).get("status") == "offline"],
            "lease_expiring_soon": [t for t in held if t["lease_expires"] and t["lease_expires"] - now < 120],
            "blocked": self.list_tasks(status="blocked"),
            "failed": self.list_tasks(status="failed"),
            "stalled_prs": [t for t in self.list_tasks()
                            if t["status"] in ("review", "changes_requested", "approved")
                            and now - t["updated_at"] > 3600],
            "pending_approvals": self.list_approvals("pending"),
            "locks": self.list_locks(),
        }

    # ---------- locks ----------
    def acquire_lock(self, resource: str, holder: str, ttl: float = 600) -> dict:
        with self._lock:
            now = _now()
            self._x("delete from locks where expires_at < ?", (now,))
            r = self._q("select * from locks where resource=?", (resource,))
            if r and r[0]["holder"] != holder:
                raise StoreError(f"{resource!r} is locked by {r[0]['holder']}", 409)
            self._x(
                "insert into locks(resource, holder, expires_at) values(?,?,?)"
                " on conflict(resource) do update set holder=excluded.holder, expires_at=excluded.expires_at",
                (resource, holder, now + ttl),
            )
            return {"resource": resource, "holder": holder, "expires_at": now + ttl}

    def release_lock(self, resource: str, holder: str, force: bool = False) -> bool:
        r = self._q("select * from locks where resource=?", (resource,))
        if not r:
            return False
        if r[0]["holder"] != holder and not force:
            raise StoreError(f"{resource!r} is locked by {r[0]['holder']}", 403)
        self._x("delete from locks where resource=?", (resource,))
        return True

    def list_locks(self) -> list[dict]:
        self._x("delete from locks where expires_at < ?", (_now(),))
        return [_row(r) for r in self._q("select * from locks order by resource")]

    # ---------- approvals ----------
    def request_approval(self, room: str, requester: str, action: str, detail: str = "", kind: str = "generic",
                         task_id: int | None = None, ref: str | None = None,
                         options: list[str] | None = None) -> dict:
        self.require_room(room)
        aid = self._insert(
            "insert into approvals(room, requester, action, detail, kind, task_id, ref, options, created_at)"
            " values(?,?,?,?,?,?,?,?,?)",
            (room, requester, action, detail, kind, task_id, ref, json.dumps(options or []), _now()),
        )
        return self.get_approval(aid)

    def answer(self, aid: int, by: str, answer: str) -> dict:
        """A person's answer to a question an agent asked: one of its choices, or their own words."""
        a = self.get_approval(aid)
        if not a or a["kind"] != "question":
            raise StoreError(f"no question {aid}", 404)
        if a["status"] != "pending":
            raise StoreError(f"question {aid} is already {a['status']}", 409)
        answer = (answer or "").strip()
        if not answer:
            raise StoreError("an answer needs some text")
        self._x("update approvals set status='answered', decided_by=?, reason=?, decided_at=? where id=?",
                (by, answer, _now(), aid))
        return self.get_approval(aid)

    # ---------- machines and the workers they keep running ----------
    MACHINE_ALIVE = 30      # seconds without a report after which a machine counts as away
    WORKER_ALIVE = 150      # a worker asks for work at least this often; longer and it is not running

    def set_fleet(self, agent: str, machine: str, preset: str, by: str, parallel: int = 1,
                  ask_permission: bool = False, desired: str = "run", managed: bool = False,
                  supervise: bool = False) -> dict:
        """Who should run this agent's worker. A row the hub manages may have no machine yet: the hub finds one."""
        a = self.get_agent(agent)
        if not a or a["kind"] != "agent":
            raise StoreError(f"no agent {agent!r}", 404)
        if desired not in ("run", "stop"):
            raise StoreError("desired must be run or stop")
        if machine or (desired == "run" and not managed):   # only the hub's own may wait for a machine
            check_name(machine, "machine name")
        self._x("delete from fleet where agent=?", (agent,))
        self._x("insert into fleet(agent, machine, preset, parallel, ask_permission, desired, managed, supervise,"
                " updated_by, updated_at) values(?,?,?,?,?,?,?,?,?,?)",
                (agent, machine, preset, parallel, int(ask_permission), desired, int(managed), int(supervise), by,
                 _now()))
        return self.get_fleet(agent)

    def get_fleet(self, agent: str) -> dict | None:
        r = self._q("select * from fleet where agent=?", (agent,))
        return _row(r[0]) if r else None

    def update_fleet(self, agent: str, by: str, **fields) -> dict:
        """Change part of what is wanted of a worker; the hub's staffing does, as the project's work changes."""
        bad = set(fields) - {"machine", "preset", "desired", "supervise", "idle_since", "ask_permission"}
        if bad:
            raise StoreError(f"cannot change {sorted(bad)}")
        fields = {k: int(v) if isinstance(v, bool) else v for k, v in fields.items()}
        cols = ", ".join(f"{k}=?" for k in fields)      # column names checked against the list above
        self._x(f"update fleet set {cols}, updated_by=?, updated_at=? where agent=?",  # noqa: S608 # nosec B608
                (*fields.values(), by, _now(), agent))
        return self.get_fleet(agent)

    def list_fleet(self, machine: str | None = None) -> list[dict]:
        rows = self._q("select * from fleet where machine=? order by agent", (machine,)) if machine else \
            self._q("select * from fleet order by agent")
        return [_row(r) for r in rows]

    def remove_fleet(self, agent: str) -> None:
        self._x("delete from fleet where agent=?", (agent,))

    def machine_seen(self, name: str, host: str, version: str, repos: dict, report: list,
                     clis: list[str] | None = None, owner: str = "", accept: int = 0,
                     accept_in: list[str] | None = None) -> dict:
        """A laptop's daemon reported. Whose laptop it is and its token stay as they are; a laptop nobody owns
        yet becomes `owner`'s. `accept`: how many agents the hub may start there by itself, in which projects."""
        check_name(name, "machine name")
        said = (host[:200], version[:40], json.dumps(repos), json.dumps(report),
                json.dumps(sorted({str(c)[:40] for c in clis or []})), _now(), max(0, int(accept)),
                json.dumps(sorted({str(w)[:64] for w in accept_in or []})))
        if self.get_machine(name):
            self._x("update machines set host=?, version=?, repos=?, report=?, clis=?, last_seen=?, accept=?,"
                    " accept_in=? where name=?", (*said, name))
            if owner:
                self._x("update machines set owner=? where name=? and owner=''", (owner, name))
        else:
            self._x("insert into machines(host, version, repos, report, clis, last_seen, accept, accept_in, name,"
                    " owner) values(?,?,?,?,?,?,?,?,?,?)", (*said, name, owner))
        return self.get_machine(name)

    def get_machine(self, name: str) -> dict | None:
        return next((m for m in self.list_machines() if m["name"] == name), None)

    def list_machines(self) -> list[dict]:
        out = [_row(r) for r in self._q("select * from machines order by name")]
        for m in out:
            m["online"] = _now() - m["last_seen"] < self.MACHINE_ALIVE
        return out

    def claim_machine(self, name: str, owner: str) -> tuple[dict, str]:
        """A token for this laptop's daemon. The laptop becomes `owner`'s if it is nobody's; a token it had
        stops working. Only its hash is kept."""
        check_name(name, "machine name")
        m = self.get_machine(name)
        if m and m["owner"] and m["owner"] != owner:
            raise StoreError(f"the laptop {name!r} is {m['owner']}'s: pick another name", 409)
        token = MACHINE_TOKEN + secrets.token_urlsafe(32)
        if m:
            self._x("update machines set owner=?, token=? where name=?", (owner, _kept(token), name))
        else:       # known before it ever reported: last seen never
            self._x("insert into machines(name, last_seen, owner, token) values(?,?,?,?)",
                    (name, 0, owner, _kept(token)))
        return self.get_machine(name), token

    def reserve_machine(self, name: str, owner: str) -> dict:
        """A laptop that has not reported yet, named by the person who will run its daemon: theirs from now."""
        check_name(name, "machine name")
        if not self.get_machine(name):
            self._x("insert into machines(name, last_seen, owner) values(?,?,?)", (name, 0, owner))
        return self.get_machine(name)

    def machine_by_token(self, token: str) -> dict | None:
        if not token or not token.startswith(MACHINE_TOKEN):
            return None
        r = self._q("select name from machines where token=?", (_kept(token),))
        return self.get_machine(r[0]["name"]) if r else None

    def remove_machine(self, name: str) -> None:
        """Forget a laptop: its token stops working, and what was asked to run there is no longer asked for
        (the hub finds another laptop for the workers it runs itself)."""
        self._x("update fleet set machine='', desired='stop' where machine=? and managed=1", (name,))
        self._x("delete from fleet where machine=? and managed=0", (name,))
        self._x("delete from machines where name=?", (name,))

    def fleet_view(self) -> dict:
        """Who is asked to run where, and how each worker is doing as its machine last said."""
        machines = self.list_machines()
        said: dict[tuple, dict] = {}
        watching: dict[tuple, dict] = {}        # the supervisor a machine runs beside an orchestrator's worker
        for m in machines:
            for w in m["report"] if m["online"] else []:
                (watching if w.get("command") == "orchestrate" else said)[(m["name"], w.get("agent"))] = w
        agents = []
        for f in self.list_fleet():
            w = said.get((f["machine"], f["agent"]))
            online = any(m["name"] == f["machine"] and m["online"] for m in machines)
            state = (w or {}).get("state") or (
                "waiting for a machine" if f["desired"] == "run" and not f["machine"] else
                "waiting for the machine" if not online and (f["desired"] == "run" or not f["managed"]) else
                "stopped" if f["desired"] == "stop" else "starting")
            agents.append({**f, "state": state, "error": (w or {}).get("error", ""),
                           "restarts": (w or {}).get("restarts", 0), "since": (w or {}).get("since"),
                           "supervisor": (watching.get((f["machine"], f["agent"])) or {}).get("state", "")
                           if f["supervise"] else ""})
        return {"machines": machines, "agents": agents}

    # ---------- what staffing needs to know (staffing.py decides; these only read) ----------
    def working_agents(self) -> dict[str, set]:
        """agent -> the projects in which a worker of its own is asking for work right now (None: any project)."""
        rows = self._q("select agent, workspace from sessions where last_seen > ? and client like ?",
                       (_now() - self.WORKER_ALIVE, "worker:%"))
        out: dict[str, set] = {}
        for r in rows:
            out.setdefault(r["agent"], set()).add(r["workspace"])
        return out

    def held_by(self) -> dict[str, list[dict]]:
        """agent -> the tasks it is working on (claimed, not finished)."""
        out: dict[str, list[dict]] = {}
        for r in self._q(_TASKS + " where status='claimed' and claimed_by is not null order by id"):
            out.setdefault(r["claimed_by"], []).append(_row(r))
        return out

    def ready_tasks(self, workspace: str) -> list[dict]:
        """A project's open tasks that could be started now, in the order they are handed out."""
        rows = self._q(_TASKS + " where status='open' and workspace=?"
                       " order by case kind when 'fix' then 0 when 'review' then 1 else 2 end, id", (workspace,))
        return [t for t in (_row(r) for r in rows) if self._deps_done(t)]

    def unfinished(self, workspace: str) -> int:
        """How many of a project's tasks are not done yet, whatever holds them up."""
        return self._q("select count(*) as n from tasks where workspace=? and status not in ('done', 'merged')",
                       (workspace,))[0]["n"]

    def why_not(self, task: dict, agent: dict) -> str | None:
        """Why this agent cannot take the task; None when it can."""
        return self._can_take(task, agent)

    def set_runtime(self, name: str, runtime: str) -> dict:
        """The tool an agent runs on changed (its worker was started with another CLI than it was registered for)."""
        vendor, surface = RUNTIMES.get(runtime, ("custom", "terminal"))
        self._x("update agents set runtime=?, vendor=?, surface=? where name=?", (runtime, vendor, surface, name))
        return self.get_agent(name)

    # ---------- permissions ----------
    def find_rule(self, agent: str, room: str, tool: str, command: str) -> dict | None:
        """The standing answer that covers this tool call, if a person gave one. A deny wins over an allow."""
        rows = [_row(r) for r in self._q(
            "select * from permission_rules where agent=? and room=? and tool=? order by id", (agent, room, tool))]
        for behavior, covers in (("deny", denies), ("allow", allows)):
            for r in rows:
                if r["behavior"] == behavior and covers(r["pattern"], command):
                    return r
        return None

    def list_rules(self) -> list[dict]:
        return [_row(r) for r in self._q("select * from permission_rules order by id desc")]

    def delete_rule(self, rid: int) -> None:
        if not self._x("delete from permission_rules where id=?", (rid,)):
            raise StoreError(f"no standing answer {rid}", 404)

    def decide_permission(self, aid: int, by: str, decision: str, message: str = "") -> tuple[dict, dict | None]:
        """A person's answer to a permission request. "Always" also becomes a standing answer for that agent,
        that room and that tool (for a command: what begins the same way)."""
        a = self.get_approval(aid)
        if not a or a["kind"] != "permission":
            raise StoreError(f"no permission request {aid}", 404)
        if a["status"] != "pending":
            raise StoreError(f"permission request {aid} is already {a['status']}", 409)
        if decision not in DECISIONS:
            raise StoreError(f"decision must be one of {', '.join(DECISIONS)}")
        allow, rule = decision.startswith("allow"), None
        if decision.endswith("always"):
            rid = self._insert(
                "insert into permission_rules(agent, room, tool, pattern, behavior, created_by, created_at)"
                " values(?,?,?,?,?,?,?)",
                (a["requester"], a["room"], a["ref"] or "", (a["options"] or [""])[0], "allow" if allow else "deny",
                 by, _now()))
            rule = _row(self._q("select * from permission_rules where id=?", (rid,))[0])
        self._x("update approvals set status=?, decided_by=?, reason=?, decided_at=? where id=?",
                ("approved" if allow else "rejected", by, message.strip() or SAID[decision], _now(), aid))
        return self.get_approval(aid), rule

    def pending_merge_approval(self, task_id: int) -> dict | None:
        r = self._q("select * from approvals where kind='merge' and task_id=? and status='pending'", (task_id,))
        return _row(r[0]) if r else None

    def get_approval(self, aid: int) -> dict | None:
        r = self._q("select * from approvals where id=?", (aid,))
        return _row(r[0]) if r else None

    def list_approvals(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self._q("select * from approvals where status=? order by id desc", (status,))
        else:
            rows = self._q("select * from approvals order by id desc limit 200")
        return [_row(r) for r in rows]

    def decide_approval(self, aid: int, by: str, approve: bool, reason: str = "") -> dict:
        a = self.get_approval(aid)
        if not a:
            raise StoreError(f"no approval {aid}", 404)
        if a["status"] != "pending":
            raise StoreError(f"approval {aid} already {a['status']}", 409)
        if a["kind"] == "question":
            raise StoreError(f"#{aid} is a question: answer it", 409)
        self._x(
            "update approvals set status=?, decided_by=?, reason=?, decided_at=? where id=?",
            ("approved" if approve else "rejected", by, reason, _now(), aid),
        )
        return self.get_approval(aid)

    # ---------- memory ----------
    def remember(self, agent: str, key: str, value: str) -> None:
        self._x(
            "insert into memory(agent, key, value, updated_at) values(?,?,?,?)"
            " on conflict(agent, key) do update set value=excluded.value, updated_at=excluded.updated_at",
            (agent, key, value, _now()),
        )

    def recall(self, agent: str, key: str | None = None) -> list[dict]:
        if key:
            rows = self._q("select * from memory where agent=? and key=?", (agent, key))
        else:
            rows = self._q("select * from memory where agent=? order by key", (agent,))
        return [_row(r) for r in rows]

    def forget(self, agent: str, key: str) -> None:
        self._x("delete from memory where agent=? and key=?", (agent, key))
