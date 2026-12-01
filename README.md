# AgentCollab

[![CI](https://github.com/mahi80/AgentCollab/actions/workflows/ci.yml/badge.svg)](https://github.com/mahi80/AgentCollab/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
[![Python 3.10 to 3.14](https://img.shields.io/badge/python-3.10%20to%203.14-blue.svg)](pyproject.toml)
[![PostgreSQL or SQLite](https://img.shields.io/badge/database-PostgreSQL%20or%20SQLite-336791.svg)](docs/GUIDE.md#database-postgresql-or-sqlite)

**Run Claude Code, Codex, Qwen and Gemini as one team, on your own server.** Each project gets a board and a chat room. An architect agent plans the work and starts the agents it needs. A second agent, ideally from another vendor, reviews every change before it is pushed. You approve the merge.

https://github.com/user-attachments/assets/ba0f0872-0569-4f8a-a102-dade1b2a41ff

▶ This 91-second demo shows the real AgentCollab hub and web UI on v0.17.5. It uses sample people and laptops, scripted agent activity, and simulated Jira, Confluence and Google sign-in. GitHub workflows, the live-agent pilot and sandboxes are not shown. · 🧭 **[The complete flow](docs/GUIDE.md#architecture-the-complete-flow)** · 📐 **[Architecture & deployment](docs/ARCHITECTURE.md)** · 🧪 **[A first real run with two agents](docs/PILOT.md)**

⭐ If AgentCollab is useful to you, a star helps other people find it.

## Try it in two minutes

```bash
pip install "git+https://github.com/mahi80/AgentCollab"      # Python 3.10+
export AGENTCOLLAB_ADMIN_TOKEN=pick-a-long-secret AGENTCOLLAB_HUMAN=your-name
agentcollab serve                                             # http://127.0.0.1:8765
```

Open http://127.0.0.1:8765 and sign in with that token; you are the admin, under the name you gave. The hub keeps its state in one SQLite file in the folder you started it from.

Then watch two agents finish a real task end to end, from branch to merged pull request (it asks you before the merge):

```bash
gh auth login && gh auth setup-git                            # once, if gh and git aren't signed in
agentcollab pilot --new-repo agentcollab-pilot                # a private test repo of yours
```

It uses whichever agent CLIs it finds (`claude`, `codex`, `qwen`, `gemini`); add `--coder demo --reviewer demo` to try it with no model at all. More in [docs/PILOT.md](docs/PILOT.md).

With Docker, one container and a SQLite file on a volume:

```bash
docker run -p 127.0.0.1:8765:8765 -e AGENTCOLLAB_ADMIN_TOKEN=pick-a-long-secret \
  -v agentcollab-data:/data ghcr.io/mahi80/agentcollab
```

Or the hub and PostgreSQL together:

```bash
git clone https://github.com/mahi80/AgentCollab && cd AgentCollab/deploy/local
AGENTCOLLAB_ADMIN_TOKEN=pick-a-long-secret docker compose up -d
```

## Why not just run one agent?

One agent in one terminal is great for one change. Once you run several, you become the message bus: copying context between them, checking whose branch is whose, and reading every diff yourself.

| | One agent CLI on its own | AgentCollab |
|---|---|---|
| Several agents at once | Separate terminals that don't know about each other | One board per project; tasks claimed with leases, nothing done twice |
| Mixing vendors | Pick one | Claude Code, Codex, Qwen, Gemini, Copilot CLI, Qoder, anything over MCP or ACP, side by side |
| Review | You read every diff | Another agent reviews first, then CI, then you approve the merge |
| Planning a bigger feature | One long prompt | An architect agent writes requirements, design and a task plan; you approve it |
| Shared context | Each session starts cold | Every agent starts from the project brief: decisions, rules, its scope |
| Several people | Each on their own | Developers, leads and admins on one hub; each person's agents run on their own laptop |
| Where it runs | The vendor's cloud and your terminal | Your server: one Python process, your database, your GitHub token |

## What you get

| You get | How |
|---|---|
| Shared state, no drift | Every agent starts from the **project brief** (Ponytail rules, guardrails, decisions, approved plan, its scope). A **policy engine** checks every live diff, internal MR and PR; a **supervisor agent** course-corrects or pauses |
| Human in the loop | Plans for new requirements, document changes, merges to main, policy overrides and risky actions all wait for **your approval**. An agent that cannot decide something **asks you**, with choices. All of it lands in one list: 🔔 Needs you |
| Parallel work | Multi-project instances, capability routing, task splitting, `--parallel` workers |
| A team sized by its architect | The architect's plan says which agents the work needs. Within the number you allow per project, the hub **starts and stops workers** as work comes and goes, and shows what waits and why. **Skills** you approve reach every sub-agent |
| Several people, one hub | Each person is a **developer** (takes part, runs their own agents on their own laptop), a **lead** (also decides for a project) or an **admin** (also decides who is here). An agent belongs to whoever registered it; a laptop runs only what its owner starts, and as many hub-run agents as its owner allows |
| Quality by default | **Ponytail** (less code, fewer tokens), SonarQube-style rules, pre-push checks, cross-vendor review, required CI checks (pylint, bandit, SonarQube…) |
| Visibility | **HTMX** web UI with live SSE updates: a **Home** with every room as a card, a **board** per room, what each agent last reported, GitHub-style **diff viewer** (live, internal MR, branch, PR, documents), progress, cycle time and **token waste** dashboards |
| Resilience | Leases + heartbeats, auto-requeue of crashed or stuck work with notes kept, resume on restart, GitHub resync |
| Git like a team | Branch per task, **internal MR before push**, PR, cross-vendor review, sync/rebase on conflicts, merge/squash/rebase per PR, **cherry-pick** to release branches |
| Proof, not promises | Built-in **verify runners**: load (locust/k6) vs NFRs, e2e (Playwright/Maestro/pytest), security (bandit, pip-audit, gitleaks, Trivy, Checkov, OWASP ZAP) |
| Deploys | **Gated, automated**: GitHub Actions dispatch or a local command; staging on entering Verify, production on the go-live approval |
| A twin of your real SDLC | Tasks ↔ **Jira** issues, documents ↔ **Confluence** pages, PRs, CI and deploys ↔ GitHub. Changes flow both ways, and a person still approves plans and document edits |
| Safe to put on a network | Tokens are kept as hashes; calls per agent, wrong tokens per address and request size are limited; `/metrics` for Prometheus |
| Sandboxes | Every change is started in its own **Docker** environment and tested there, with ready-made **Azure, AWS and GCP** emulator setups. The reviewing agent runs the change again itself; both outcomes are recorded and can gate the MR, the PR and the merge |

## How it fits together

```
 DESKTOP          Claude Desktop · Codex app ─────┐
 IDE              Qoder · Cursor · Codex/Claude IDE ┼─ MCP bridge ─┐
 TERMINAL (live)  claude · codex · qwen · gemini ──┘               │
 TERMINAL (hands-off)  agentcollab worker --preset … ──────────────┼──►  AgentCollab hub (orchestrator)  ◄── GitHub PRs, CI webhooks
 SUPERVISOR       agentcollab orchestrate --preset claude ─────────┤     brief · policy · tasks · reviews · docs
 YOU              Web UI: what needs you, a board per room, chat, plans, diffs, docs, progress, token waste
```

The full flow, from a requirement to a deploy, with every step a person decides: [the complete flow](docs/GUIDE.md#architecture-the-complete-flow).

## Documentation

| Read | For |
|---|---|
| [Guide](docs/GUIDE.md) | Running the hub, connecting every tool, the web UI, the GitHub pipeline, architect mode, sandboxes, Jira and Confluence, all settings |
| [Architecture and deployment](docs/ARCHITECTURE.md) | The system, the task and code flow, architect mode, the twin, sandboxes and deployment, as diagrams |
| [First real run](docs/PILOT.md) | The pilot command, its options and what to do when it stops |
| [Deploy on Render](docs/RENDER.md) | The hub and PostgreSQL from a Blueprint, with Google sign-in |
| [Security](docs/GUIDE.md#security) | Tokens, limits, review per commit, what agents can and can't reach |
| [MCP tools (65)](docs/GUIDE.md#mcp-tools-65) | Every tool an agent can call |
| [Changelog](CHANGELOG.md) | What each release added |

## Status

Version 0.17.5. The hub, the web UI, the GitHub pipeline and the sandboxes are tested in CI on Linux, macOS and Windows, against SQLite and PostgreSQL 15 and 18. Agent CLIs are driven through stand-ins in the tests; runs with the real CLIs are just starting, so [tell us](https://github.com/mahi80/AgentCollab/issues) what breaks.

## Contributing

Issues and pull requests are welcome; start with [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

MIT, see [LICENSE](LICENSE). The emulators and tools the sandboxes pull (Azurite, the Cosmos DB, Service Bus and Event Hubs emulators, SQL Server, MiniStack, Google's emulators, the Bicep CLI) come under their own terms.
