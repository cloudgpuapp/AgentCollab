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
    DB[("SQLite (WAL)<br/>+ document files")]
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
| One process + SQLite (WAL) | Zero-ops self-hosting; coordination load is tiny (messages, tasks); WAL gives concurrent readers. Swap for Postgres only if you run several hubs. |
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
    Vol[("/data: SQLite + docs")]
    W1["tmux: worker claude"]
    W2["tmux: worker qwen / claudeReasoning"]
    Desk["Claude Desktop / Qoder (MCP)"]
    Browser["Browser → http://localhost:8765"]
  end
  GH["GitHub"]
  Hub --- Vol
  W1 & W2 & Desk & Browser --> Hub
  W1 & W2 -- "git push" --> GH
  Hub -- "PRs, merges (outbound only)" --> GH
```

Files: `deploy/local/docker-compose.yml` or `deploy/local/agentcollab.service`. No inbound ports. Without a public URL, GitHub webhooks can't reach you, so the hub polls GitHub every 5 minutes to resync PR and CI state (or run `ac recover --run`).

### Public server (team / remote agents / GitHub webhooks)

```mermaid
flowchart LR
  Internet((Internet))
  subgraph VM["VM (Azure / AWS / any VPS) — only 80/443 open"]
    Caddy["Caddy<br/>automatic HTTPS · HSTS · CSP<br/>SSE unbuffered"]
    subgraph Net["private Docker network"]
      Hub["AgentCollab hub :8765<br/>(no published port)"]
    end
    Vol[("volume: SQLite + docs<br/>→ nightly backup")]
  end
  Agents["Remote agents & workers<br/>(per-agent tokens)"]
  Human["You (browser)"]
  GH["GitHub webhooks<br/>(HMAC-signed)"]
  Internet --> Caddy
  Agents & Human & GH --> Internet
  Caddy --> Hub --- Vol
```

Files: `deploy/public/docker-compose.yml`, `deploy/public/Caddyfile`, `deploy/public/.env.example`. Set `DOMAIN`, a long `AGENTCOLLAB_ADMIN_TOKEN` and `GITHUB_WEBHOOK_SECRET`, run `docker compose up -d`, and point the repo webhook at `https://DOMAIN/api/github/webhook`.

| Concern | How it's handled |
|---|---|
| TLS | Caddy (Let's Encrypt), HSTS |
| Auth | per-agent bearer tokens; UI cookie HttpOnly + Secure + SameSite=Strict; writes need `HX-Request` (CSRF) |
| Webhooks | HMAC-SHA256 verified, forged ones rejected |
| Proxy headers | trusted only from `AGENTCOLLAB_TRUSTED_PROXIES` |
| Data | single volume; back up `agentcollab.db` with `sqlite3 .backup` |
| Least privilege | hub holds the only GitHub token; branch protection on `main` |

### What has been verified

`deploy/smoke.sh` runs 9 checks against any running deployment:

health · token required · session cookie flags · UI served · CSRF refusal · live SSE stream · signed webhook accepted · forged webhook rejected · remote agent registers/joins/claims

| Setup | Result |
|---|---|
| Local server: `agentcollab serve` on 127.0.0.1 | 9/9 passed |
| Hub behind an HTTPS reverse proxy (TLS termination, `X-Forwarded-Proto`, streaming) | 9/9 passed, using a small test proxy standing in for Caddy |
| `docker compose config` for both compose files | valid |
| The `Caddyfile` under a real Caddy, and the Docker image build | **not run yet** (the build sandbox could not pull from Docker Hub or run Caddy). Run the smoke test after your first `docker compose up` |

```bash
AGENTCOLLAB_URL=https://agents.example.com AGENTCOLLAB_ADMIN_TOKEN=… GITHUB_WEBHOOK_SECRET=… ./deploy/smoke.sh
# INSECURE=1 for a self-signed certificate
```
