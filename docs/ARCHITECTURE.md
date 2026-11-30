# AgentCollab architecture

## 1. System architecture

```mermaid
flowchart LR
  subgraph Human["👤 One human in the loop"]
    UI["Web UI (HTMX + SSE)"]
    CLI["Terminal cockpit<br/>agentcollab watch · diff · approvals"]
  end

  subgraph Agents["🤖 Agents — any surface, any vendor"]
    D["Desktop / IDE<br/>Claude Desktop · Codex app · Qoder · Cursor"]
    T["Terminal workers<br/>claude · codex · qwen · gemini"]
    CR["claudeReasoning<br/>(self-hosted, open models)"]
    SUP["Orchestrator / supervisor<br/>agentcollab orchestrate"]
  end

  subgraph Hub["AgentCollab hub (FastAPI · one process)"]
    API["REST API + SSE + WS"]
    ORCH["Orchestrator<br/>brief · policy engine · decisions"]
    SDLC["Architect mode<br/>roles · stage gates · traceability"]
    PIPE["Git pipeline<br/>internal MR · PR · review · sync · merge · cherry-pick"]
    REC["Recovery<br/>leases · heartbeats · resync"]
    STAFF["Staffing<br/>the architect's team · a limit a person sets · start and stop through the daemon"]
    SKILLS["Skills<br/>approved documents · listed in every brief"]
    VER["Verify runners<br/>locust/k6 · Playwright · bandit · pip-audit · Trivy · ZAP"]
    DEP["Deployments<br/>GitHub Actions dispatch · local command"]
    TWIN["Twin<br/>reconciles tasks ↔ issues, documents ↔ pages"]
    DB[("PostgreSQL<br/>(or a SQLite file)<br/>+ document files on disk")]
  end

  GH["GitHub<br/>repos · PRs · Actions · webhooks"]
  ATL["Jira · Confluence<br/>issues · pages · webhook"]
  SBX["Docker sandbox per task<br/>(on the worker's machine)"]
  RULES["Ponytail rules"]

  UI <--> API
  CLI <--> API
  D -- "MCP (stdio bridge)" --> API
  T -- "worker · SDK" --> API
  CR -- "adapter + its MCP bridge" --> API
  SUP --> API
  API --- ORCH & SDLC & PIPE & REC & VER & DEP & TWIN
  ORCH & SDLC & PIPE & REC & DEP & TWIN --- DB
  TWIN <-- "REST · poll or webhook" --> ATL
  T -- "compose up · test · down" --> SBX
  T -- "sandbox outcome" --> API
  PIPE <-- "REST + webhooks" --> GH
  DEP -- "workflow_dispatch" --> GH
  T -- "git push (own creds)" --> GH
  ORCH -. "fetched + cached" .- RULES
```

**Design choices**

| Choice | Why |
|---|---|
| One process, PostgreSQL or SQLite | The coordination load is small (messages, tasks), so one process is enough and keeps live updates simple. PostgreSQL gives durable, backed-up, inspectable state; SQLite keeps a laptop install to one file. The store speaks one portable SQL dialect (`agentcollab/db.py` adapts placeholders, keys and types). Running several hubs would need a shared event channel first: live updates are in memory. |
| Pull-based task board with atomic claims | Any number of agents/instances can join or crash without coordination; no double work. |
| Leases + heartbeats | A crashed or stuck agent's work returns to the queue with its branch and notes. |
| Agents never hold the GitHub token | The hub alone opens PRs/merges; agents only push their own branches → least privilege. |
| Deterministic policy engine + LLM supervisor | Hard guarantees (secrets, protected paths, scope, budgets) don't depend on a model's judgement. |
| HTMX + SSE UI | Server-rendered, no build step, live updates over one stream; same API rules as agents. Home lists what waits for a person and shows a card per room; a room has a board (Work) and a chat. Its two typefaces (Bricolage Grotesque, Figtree) are served from the hub, like the two scripts; who somebody is shows as a face (an emoji on the tint of their role, `FACES` in `ui.py`). |
| The twin reconciles, it does not forward events | Each pass compares the hub with what every link last pushed or saw and closes the gap. A crash, a restart or an Atlassian outage therefore loses nothing, and repeating a pass changes nothing. |
| Sandbox evidence comes from the worker | The model can claim its tests passed; the worker actually ran them in a fresh environment and recorded the output. Reviewers and gates rely on the record, and CI stays the independent check. |

## 2. Task and code flow

```mermaid
sequenceDiagram
  autonumber
  actor H as Human
  participant A as Coder agent
  participant R as Reviewer agent (other vendor)
  participant Hub as AgentCollab
  participant G as GitHub
  H->>Hub: requirement / task
  A->>Hub: claim (atomic) → branch agent/<a>/t<id>
  loop while working
    A->>Hub: heartbeat + live diff
    Hub->>Hub: policy check (secrets, scope, size, tokens)
  end
  opt pre_push_review (internal MR)
    A->>Hub: MR with the unpushed change (a patch git applies)
    R->>Hub: approve / changes
  end
  A->>G: git push branch
  A->>Hub: open_pr
  Hub->>G: create PR
  Hub->>R: review task
  R->>Hub: approve / changes → fix loop
  G-->>Hub: CI webhook (lint · pylint · bandit · tests · SonarQube)
  Hub->>H: merge approval (review ✅ CI ✅)
  H->>Hub: approve
  Hub->>G: merge (squash/merge/rebase) · delete branch
```

## 3. Architect mode (SDLC)

The same path with who does what at every stage, one task step by step and where a person decides is in the README: [Architecture: the complete flow](../README.md#architecture-the-complete-flow).

```mermaid
flowchart LR
  R[Requirement + BRD/notes] --> D[Discovery<br/>NFRs]
  D -->|gate| A[Architecture<br/>ADRs · HLD · cloud cost · threat model]
  A -->|gate| L[Design<br/>LLD · OpenAPI · data · IAM · network · test plan]
  L -->|gate| B[Build<br/>plan → parallel role tasks]
  B -->|gate + staging deploy| V[Verify<br/>runners: load · e2e · security]
  V -->|gate| Rel[Release<br/>IaC · pipelines · runbook]
  Rel -->|go-live gate = production deploy| O[Operate]
```

### The team, the gate and skills

| | Who decides | What the hub does (module) |
|---|---|---|
| The shape of the team (roles, how many of each) | The architect: in its plan, later with `propose_team` | Keeps it with the project; works one out from a plan's tasks when the plan names none (`staffing.py`) |
| How many agents may run for the project at once | A person; 0 by default | Never starts more. When work is held up only by that number, it asks the person once |
| Which agent runs now | The hub | One round per machine heartbeat (every 5 s) and on every change of team or limit: it starts a worker it manages when a ready task has nobody free to take it, and stops one idle for 15 minutes. A daemon is told an agent's name and one of seven CLIs, never a command |
| Who does a task | Agents pull by role; the project's orchestrator may reassign | `assign_task`; the supervisor (`agentcollab orchestrate`) decides on what the team view puts to it: `TEAM`, `ASSIGN`, `RESUME`, or a message to the person |
| The stage gate | A person | The hub requests it as soon as the stage has no blockers, with the requirement ids that have no finished task (leaving Build) or no test evidence (leaving Verify, Release). A rejected gate is not requested again by the hub |
| Skills | A person approves each | A skill is a document of kind `skill` (its `SKILL.md`, then its text files under marker lines). The brief lists approved skills; a worker lays them out under `.agentcollab/skills/` in the task's worktree, which git is told to ignore (`skills.py`) |

## 4. A twin of the delivery process

Every object the agents work on has a counterpart in a system your team already uses. The `links` table is the registry: one row per pair, with what was last pushed or seen.

```mermaid
flowchart LR
  subgraph HUB["AgentCollab hub"]
    RQ["Requirement<br/>(plan task)"]
    DOC["Documents<br/>BRD · HLD · LLD · runbook"]
    TK["Tasks<br/>work · document · cherry-pick"]
    PR["Branch · PR · review · CI"]
    DP["Deployments"]
    EV["Sandbox run per task"]
  end
  subgraph REAL["Systems of record"]
    JE["Jira<br/>epic or story"]
    CF["Confluence pages"]
    JI["Jira issues<br/>status · comments"]
    GH["GitHub<br/>PRs · checks · Actions"]
    DK["Docker<br/>compose project per task"]
  end
  JE -- "label agent-ready → plan, you approve" --> RQ
  RQ -- "issue + status" --> JE
  DOC -- "approved version → page" --> CF
  CF -- "page edit → proposed version, you approve" --> DOC
  TK -- "issue · status · milestone comments" --> JI
  JI -- "comments · edits · closed" --> TK
  PR <-- "REST + webhooks · issue key in branch and PR title" --> GH
  DP -- "workflow_dispatch" --> GH
  EV <-- "up · test · logs · down" --> DK
```

| Rule | How it is kept |
|---|---|
| An issue is created once | The link row is written first with a marker; the issue carries the marker as a label. A create whose answer is lost is found by that label on the next pass |
| The hub does not fight a person | It pushes a status only when the task's status changed since the last push. A status set in Jira is recorded, acted on once (close the task, or ask), and left alone |
| A human approves | Imported epics and stories become plan tasks. A page edit becomes a proposed document version. Both use the approvals that agents' work already goes through |
| No page is overwritten by accident | A page with the same title that the hub did not publish stops the publish. A page edited since the last look is pulled in as a proposal before the approved version is written |
| Outages are harmless | State lives in `links.synced`; a pass is idempotent. After a restart the hub asks Jira for everything updated in the last week |

## 5. Sandboxes

```mermaid
sequenceDiagram
  autonumber
  participant A as Coder agent
  participant W as Author's worker
  participant D as Docker (each worker's machine)
  participant Hub as AgentCollab (orchestrator)
  participant R as Reviewer's worker and agent
  W->>D: compose config → safety check
  W->>D: compose up --wait (project ac-<workspace>-t<id>)
  W->>A: run with the services up
  A-->>W: change made
  W->>D: up again (rebuild) · run the project's test command
  W->>Hub: outcome (command, services, output, logs)
  Hub->>Hub: findings · 3 failed runs in a row → pause the task, ask a person
  W->>D: compose down -v
  Hub->>R: review task: the diff and the author's recorded run
  R->>D: throwaway worktree (PR head, or the MR's patch on its base) · own compose project · same tests
  R->>Hub: its own outcome
  alt the reviewer's run failed
    Hub->>W: changes requested, with the failing output
  else passed and approved
    Note over Hub: merge request / pull request / merge may proceed
  end
```

| Setting | Effect |
|---|---|
| `required` | The author's worker must record a passing run before a merge request, a pull request and a merge |
| `verify` | The reviewer runs the change in its own sandbox; no approval and no merge without that run, and a failing run forces "changes" |
| `policy.max_sandbox_failures` (3) | That many runs in a row without a pass pause the task for a person |
| `timeout` (900 s) · `up_timeout` (300 s) | How long the test command may take, and how long the services may take to start (image builds and pulls included) |

Starters (`agentcollab/starters`: `app`, `azure`, `azure-messaging`, `aws`, `gcp`) are compose files with a `tests` container; nothing is published on the host, the test command runs inside the sandbox's network.

A run begins when `compose up --wait` returns, so a service with a healthcheck is waited for and recorded as `healthy`. `examples/azure-function` uses that as a gate: its test runner's healthcheck asks Cosmos DB, Blob Storage, Redis and the Function app, and only then do the tests (the Function, its Data Factory pipeline, its Container App definition) start.

## 6. Deployment

### Local server (one machine / LAN)

```mermaid
flowchart LR
  subgraph Machine["Your machine or a LAN server"]
    Hub["agentcollab serve<br/>127.0.0.1:8765<br/>(systemd or Docker)"]
    PG[("PostgreSQL<br/>(own volume)")]
    Vol[("document files")]
    W1["tmux: worker claude"]
    W2["tmux: worker qwen / claudeReasoning"]
    Desk["Claude Desktop / Qoder (MCP)"]
    Browser["Browser → http://localhost:8765"]
  end
  GH["GitHub"]
  Hub --- PG
  Hub --- Vol
  W1 & W2 & Desk & Browser --> Hub
  W1 & W2 -- "git push" --> GH
  Hub -- "PRs, merges (outbound only)" --> GH
```

Files: `deploy/local/docker-compose.yml` (hub + PostgreSQL 17) or `deploy/local/agentcollab.service` (SQLite file unless `AGENTCOLLAB_DATABASE_URL` is set). No inbound ports; PostgreSQL is not published at all. Without a public URL, GitHub webhooks can't reach you, so the hub polls GitHub every 5 minutes to resync PR and CI state (or run `ac recover --run`).

### Public server (team / remote agents / GitHub webhooks)

```mermaid
flowchart LR
  Internet((Internet))
  subgraph VM["VM (Azure / AWS / any VPS) — only 80/443 open"]
    Caddy["Caddy<br/>automatic HTTPS · HSTS · CSP<br/>SSE unbuffered"]
    subgraph Net["private Docker network"]
      Hub["AgentCollab hub :8765<br/>(no published port)"]
    end
    PG[("PostgreSQL<br/>(own volume)<br/>→ pg_dump backup")]
    Vol[("document files")]
  end
  Agents["Remote agents & workers<br/>(per-agent tokens)"]
  Human["You (browser)"]
  GH["GitHub webhooks<br/>(HMAC-signed)"]
  Internet --> Caddy
  Agents & Human & GH --> Internet
  Caddy --> Hub --- PG
  Hub --- Vol
```

Files: `deploy/public/docker-compose.yml`, `deploy/public/Caddyfile`, `deploy/public/.env.example`. Set `DOMAIN`, a long `AGENTCOLLAB_ADMIN_TOKEN`, `POSTGRES_PASSWORD` and `GITHUB_WEBHOOK_SECRET`, run `docker compose up -d`, and point the repo webhook at `https://DOMAIN/api/github/webhook`.

| Concern | How it's handled |
|---|---|
| TLS | Caddy (Let's Encrypt), HSTS |
| Auth | per-agent bearer tokens, kept as hashes in the database; UI cookie HttpOnly + Secure + SameSite=Strict; writes need `HX-Request` (CSRF) |
| Limits | calls per agent (1200 a minute), wrong tokens per address (20 in 5 minutes, then refused), request size (32 MB); in memory, per hub process |
| Metrics | `GET /metrics` (Prometheus text format) for the operator's token or `AGENTCOLLAB_METRICS_TOKEN` |
| Webhooks | HMAC-SHA256 verified, forged ones rejected |
| Proxy headers | trusted only from `AGENTCOLLAB_TRUSTED_PROXIES` |
| Data | PostgreSQL volume plus the document-files volume; back up with `docker compose exec postgres pg_dump -U agentcollab agentcollab` and a copy of the files |
| Database outage | requests get `503`, `/healthz` fails, the hub reconnects by itself |
| Least privilege | hub holds the only GitHub token; branch protection on `main` |

### People, owners and laptops

Several people share a hub; each has their own agent logins on their own laptop (`people.py` holds the rules, the hub
asks them before it acts and the web UI before it shows a button).

| | Who | What the hub does |
|---|---|---|
| Access | A person is a developer (takes part), a lead (also decides for a project) or an admin (also decides who is here). An admin invites and changes it | Every action a person takes is checked against it; 🔔 Needs you lists for each person what they may answer |
| An agent's owner | The person who registered it; the hub itself for the agents it adds to a team | Its owner or an admin starts it, gives it a new token and changes what it may do. A lead or an admin gives an agent `orchestrate` or `role:devops` |
| A laptop's owner | The person whose token it first reported with (its own token is made by that person) | A worker is started there by its owner only. The hub places its own agents there only up to the number the owner gave (`daemon --accept N`), busy workers keeping their place first; one that can decide for a project (an architect, a devops) only on a lead's or an admin's laptop, because whoever runs a worker holds its token |
| A laptop's token | Its daemon | Opens three calls: report as that laptop, list projects, fetch the token of an agent that was asked to run there. It is no person and no agent to every other call |
| A person's own token | That person, in a terminal | Shown once, kept as a hash, revoked alone; slowed down like an agent when a script loops |
| Four eyes | | A review goes to another person's agent before the author's owner's own; that person cannot approve the change themselves; a merge is a lead's or an admin's |

### What has been verified

`deploy/smoke.sh` runs 9 checks against any running deployment:

health · token required · session cookie flags · UI served · CSRF refusal · live SSE stream · signed webhook accepted · forged webhook rejected · remote agent registers/joins/claims

| Setup | How it is checked |
|---|---|
| `agentcollab serve` on SQLite and on PostgreSQL 16 | smoke test 9/9 during development |
| A real PostgreSQL restart and outage under a running hub | `503` while down, recovered without a hub restart, data intact (development, and in CI on the local stack) |
| Local compose stack: image build, hub + PostgreSQL 17 | CI on every push: smoke test, then PostgreSQL restart and hub restart with data intact |
| Public compose stack: the same behind Caddy with HTTPS | CI on every push: smoke test through Caddy (its own certificate for `localhost`), HTTP→HTTPS redirect, HSTS |
| Let's Encrypt certificate for a real domain | not covered: needs your domain and open ports 80/443 |
| Sandboxes on real Docker (start, test, logs, cleanup, isolation, refusals, every shipped compose file parsed) | CI on every push |
| The reviewer's own run (pull request head, internal MR patch), orchestrator pause | CI on every push, with a stand-in `docker` and real git |
| An internal MR reaching the reviewer byte for byte: binary files, CRLF, text that is not UTF-8, renames, mode changes, a hunk ending in a blank line | CI on every push, with real git; the author's git settings do not shape the patch |
| Starters on real Docker: `azure` (Blob, Queue, Table, Cosmos DB, Redis), `aws` (S3, SQS, DynamoDB, Secrets Manager), `gcp` (Cloud Storage, Pub/Sub, Firestore), `app` (PostgreSQL, Redis, WireMock) | `sandboxes` workflow, weekly and on change: every round trip passed on 29 Nov 2026 |
| Azure example (`examples/azure-function`): the Function's container with Cosmos DB, Blob Storage and Redis; its Data Factory pipeline evaluated by Microsoft's `data-factory-testing-framework` (on the .NET 10 runtime) and played against the sandbox; its Container App definition compiled by the Bicep CLI (v0.49.2) and compared with the running container | same workflow: all 12 checks passed on 29 Nov 2026 |
| All-in-one candidates Floci AZ and floci-gcp | same workflow: passed the starters' round trips on that date; not part of the starters |
| Starter `azure-messaging`: Service Bus (queue, topic and subscription) and Event Hubs (consumer group) with Microsoft's emulators, licence accepted in the workflow by the repository's owner | same workflow: all three round trips passed on 29 Nov 2026 |
| Sign-in with Google: the round trip, who is let in and as whom, refusals, sessions | CI on every push, against a stand-in for Google's token endpoint. Against Google itself: once, on 30 Nov 2026, on the Render deploy below (an OAuth client in Testing, one listed address): the person landed in the hub as the operator, and the audit log has the sign-in |
| `render.yaml` (hub + PostgreSQL on Render) | deployed once from the Blueprint, on 30 Nov 2026 (v0.9.0, free plans, Singapore): the image built, the hub came up with PostgreSQL 18 and `/healthz` answered. Not tried: a paid plan, a disk for uploaded files, the GitHub webhook there |
| The web UI in a browser: answering from Home, live updates, the task dialog, chat, the phone menu | by hand before a release, with Playwright against a seeded hub (0.10: 23 checks passed in Chromium, desktop and phone sizes). CI checks the pages and the event stream, not a browser |
| An agent over ACP (`--acp`): the handshake, a prompt, permission requests relayed to the hub, the plan as steps, an agent that needs a login, dies, refuses or does not finish | CI on every push, against a stand-in agent that speaks version 1 of the protocol. Not tried: a real ACP agent (Gemini CLI, Copilot CLI, OpenCode) |
| The Claude Code plugin; the `copilot` and `qoder` presets | CI: the plugin's files parse and name only tools the hub has; the presets' flags are as their vendors document them. Not tried: any of the three in the real tool |
| The daemon: start, stop, a change of what is wanted, a worker that keeps dying (longer waits each time), what cannot run and why | CI on every push, with real child processes in place of workers. By hand, once: it started a real `agentcollab worker`, which claimed a task and ran a stand-in CLI in the task's worktree. Not tried: the real agent CLIs under it, Windows |
| Staffing: a team in a plan or worked out from it, the limit, starting on demand, stopping when idle, a machine without the CLI, an agent a person runs beside the hub's, the question about the limit, the orchestrator's decisions | CI on every push, with a daemon whose workers are real child processes and a stand-in CLI for the orchestrator. By hand, once (0.15): a real daemon and real `agentcollab worker` processes on stand-in CLIs took a requirement through plan with a team, two backends side by side, review, merge and idle stop. Not tried: real agent CLIs, whose model decides how good the team it asks for is; more than one machine |
| The hub requesting a stage gate; what a gate says is not built or tested | CI on every push |
| Several people: what each access may do, owners of agents and laptops, a person's own tokens, a laptop's token and what it cannot do, placement within what each laptop takes, invites and removal, the pages each person sees | CI on every push (14 tests, with daemons that start real child processes and a stand-in for Google). By hand, once (0.16): three `agentcollab daemon` processes as three people's laptops (a lead's, two developers'), each with its own clone and laptop token, real workers on stand-in CLIs: the architect placed on the lead's laptop and a backend on each developer's, each change read by another agent before it was pushed, merged by a lead. A 0.15 database upgraded by hand on SQLite. 15 browser checks in Chromium as an admin, a lead and a developer. Not tried: separate machines, real agent CLIs |
| Skills: what counts as one, a person's upload and an agent's proposal, the brief, loading by name and by file, laying out in a worktree without reaching a commit, finding them on GitHub and in a folder | CI on every push, against a stand-in for GitHub's API and real git. By hand, once (0.15): the folder finder over a clone of `vercel-labs/agent-skills` (9 skills, the largest 156 files), and the GitHub path against GitHub itself on this repository's own `teamwork` skill. Not tried: a real agent CLI following a skill |
| Permission requests: what “always” reaches, standing answers, the answer Claude Code's `--permission-prompt-tool` reads | CI on every push, against the documented form of that answer. Not tried: a real `claude` started with `--ask-permission` |
| Limits, token hashing, metrics, lean task rows | CI on every push (SQLite, PostgreSQL 15 and 18); a 0.7.1 database upgraded by hand on both |
| Python 3.10 to 3.14 on Linux; macOS and Windows on 3.13 | CI on every push: the whole suite with stand-ins for docker and the agent CLIs. No file or child process is read in the machine's own text encoding (a test checks the source for it) |
| Agent CLIs started natively on Windows; sandboxes on macOS and Windows | not covered: on Windows workers and sandboxes belong in WSL (README: Platforms) |
| The whole path on github.com: clone, push, pull request, diff, review comment, merge | run once by hand with `agentcollab pilot` and the stand-in agent (0.8.1), in a private throwaway repository. CI runs the same command against a stand-in GitHub on every push |
| A real agent CLI (`claude`, `codex`, `qwen`, `gemini`) driven by a worker | not run yet. The flags each is started with come from its documentation (docs/PILOT.md) |
| A pipeline run in a real Data Factory (linked services, integration runtime, connectors), a real deployment (quota, permissions, network), identity rules | not covered by any sandbox here |
| Jira and Confluence (Cloud and Data Center) | in-memory stand-ins on SQLite and PostgreSQL, on every push. On a real Cloud site (Free plan, November 2026) each kind of call the hub makes was made once by hand and the API's answers were read; the stand-ins answer the same way since 0.8.2 and the answers are kept in `tests/samples/`. The hub itself has not run against a real site: `agentcollab pilot --jira-project … --confluence-space …` is that run |

```bash
AGENTCOLLAB_URL=https://agents.example.com AGENTCOLLAB_ADMIN_TOKEN=… GITHUB_WEBHOOK_SECRET=… ./deploy/smoke.sh
# INSECURE=1 for a self-signed certificate
```
