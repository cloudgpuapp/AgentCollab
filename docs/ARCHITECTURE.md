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
    VER["Verify runners<br/>locust/k6 · Playwright · bandit · pip-audit · Trivy · ZAP"]
    DEP["Deployments<br/>GitHub Actions dispatch · local command"]
    DB[("PostgreSQL<br/>(or a SQLite file)<br/>+ document files on disk")]
  end

  GH["GitHub<br/>repos · PRs · Actions · webhooks"]
  RULES["Ponytail rules"]

  UI <--> API
  CLI <--> API
  D -- "MCP (stdio bridge)" --> API
  T -- "worker · SDK" --> API
  CR -- "adapter + its MCP bridge" --> API
  SUP --> API
  API --- ORCH & SDLC & PIPE & REC & VER & DEP
  ORCH & SDLC & PIPE & REC & DEP --- DB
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
| HTMX + SSE UI | Server-rendered, no build step, live updates over one stream; same API rules as agents. |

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
    A->>Hub: MR with unpushed diff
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

## 4. Deployment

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
| Auth | per-agent bearer tokens; UI cookie HttpOnly + Secure + SameSite=Strict; writes need `HX-Request` (CSRF) |
| Webhooks | HMAC-SHA256 verified, forged ones rejected |
| Proxy headers | trusted only from `AGENTCOLLAB_TRUSTED_PROXIES` |
| Data | PostgreSQL volume plus the document-files volume; back up with `docker compose exec postgres pg_dump -U agentcollab agentcollab` and a copy of the files |
| Database outage | requests get `503`, `/healthz` fails, the hub reconnects by itself |
| Least privilege | hub holds the only GitHub token; branch protection on `main` |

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

```bash
AGENTCOLLAB_URL=https://agents.example.com AGENTCOLLAB_ADMIN_TOKEN=… GITHUB_WEBHOOK_SECRET=… ./deploy/smoke.sh
# INSECURE=1 for a self-signed certificate
```
