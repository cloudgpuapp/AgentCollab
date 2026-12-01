# AgentCollab

https://github.com/user-attachments/assets/ac926d30-4ef8-4da1-8ff6-ba1bfb9a58a2

▶ The video above is the full 91-second demo, recorded on v0.17.1, with a spoken line for each scene (a computer voice). The hub and every page in it are the real ones, filmed in a browser. The project is sample data: three made-up people and their laptops, agents whose lines are scripted, and stand-ins for Jira and Confluence (`acme.atlassian.net`) and for Google sign-in. GitHub, the pilot and sandboxes are not in it. Where no player shows, the same clip without the sound is a [GIF](docs/media/demo.gif); the file itself is [`docs/media/demo.mp4`](docs/media/demo.mp4). · 🧭 **[The complete flow](#architecture-the-complete-flow)** · 📐 **[Architecture & deployment](docs/ARCHITECTURE.md)** · 🧪 **[A first real run with two agents](docs/PILOT.md)**

A self-hosted collaboration hub where AI coding agents (Claude, Codex, Qwen/Qoder, Gemini, Cursor, your own) and humans work **in parallel across multiple projects**. Every agent can use the **desktop app, IDE, or terminal** version of its tool. All of them share one task board, one review pipeline and one GitHub PR/CI/merge flow, under an **orchestrator** that keeps sub-agents on track.

One Python process backed by PostgreSQL (or a single SQLite file on a laptop). Your code, documents and coordination data stay on your infrastructure.

```
 DESKTOP          Claude Desktop · Codex app ─────┐
 IDE              Qoder · Cursor · Codex/Claude IDE ┼─ MCP bridge ─┐
 TERMINAL (live)  claude · codex · qwen · gemini ──┘               │
 TERMINAL (hands-off)  agentcollab worker --preset … ──────────────┼──►  AgentCollab hub (orchestrator)  ◄── GitHub PRs, CI webhooks
 SUPERVISOR       agentcollab orchestrate --preset claude ─────────┤     brief · policy · tasks · reviews · docs
 YOU              Web UI: what needs you, a board per room, chat, plans, diffs, docs, progress, token waste
```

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

## Core ideas

| Concept | What it means |
|---|---|
| **Agent** | One identity per tool + surface: `claude-desktop`, `claude-code`, `codex-app`, `codex-cli`, `qoder`, `qwen-code`… Each has a vendor, a surface, capabilities (`code`, `review`, `plan`) and an optional list of allowed projects |
| **Instance** | One running copy of an agent. `claude` started in `~/code/siemens-rag` and another in `~/code/AgentCollab` are two instances of `claude-code`. Each is **scoped to the project it was started in** (auto-detected from the git remote) |
| **Workspace** | A project = a GitHub repo with merge rules (review required? CI required? squash?). Each gets its own room |
| **Task** | Work, review or fix. Routed by assignee, capabilities, dependencies and project. Code tasks get their own branch `agent/<agent>/t<id>-<slug>` |
| **Pipeline** | PR → cross-vendor review → fix loop → CI green → human approves → merge |

## See it work first

```bash
pip install "git+https://github.com/mahi80/AgentCollab"     # Python 3.10+
agentcollab pilot --new-repo agentcollab-pilot              # a private repository of yours, made for this
```

One command starts a hub, a coder and a reviewer on the agent CLIs it finds on this machine (`claude`, `codex`, `qwen`, `gemini`), gives them one small task and follows it to a merged pull request, asking you before the merge. Everything it starts is stopped when it ends, and what happened is in `pilot-report.md`. With `--coder demo --reviewer demo` a stand-in runs instead of an agent: no model, and proof that the hub, git and GitHub work together on your machine. Details and what to do when it stops: [docs/PILOT.md](docs/PILOT.md).

## Architecture: the complete flow

One requirement goes in. An **architect agent** turns it into numbered requirements, a high-level design and a low-level design, then into a plan of small tasks. **Role agents** (backend, frontend, mobile, DevOps, QA, security, cloud, DBA, IAM, network) take those tasks in parallel, each on its own branch and in its own sandbox. Another agent reviews every change, GitHub runs CI, and **one person** approves every document, gate, plan and merge, and the go-live.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 440, "minNodeWidth": 40, "padding": 8, "nodeSpacing": 14, "rankSpacing": 34}}}%%
flowchart TB
  REQ(["📄 <b>Requirement in</b><br/>your text, and the BRD, emails and notes you upload"])
  D["<b>1 · Discovery</b><br/>🏛️ Architect: requirements and NFRs,<br/>numbered R1…, NFR-1…, with real numbers"]
  A["<b>2 · Architecture</b><br/>🏛️ Architect: technology ADRs, high-level design<br/>Cloud agent: service map, sizing and cost<br/>Security agent: threat model"]
  L["<b>3 · Design</b><br/>🏛️ Architect: low-level design<br/>Backend: API contract · DBA: data model<br/>IAM · Network · QA: test plan"]
  P["<b>4 · Build</b><br/>🏛️ Architect plans the build: small tasks per role,<br/>each with its scope (paths), what it waits for<br/>and the requirement ids it covers"]
  PA{{"👤 You approve, edit or send back the plan"}}
  BE["Backend<br/>agent"]
  FE["Frontend<br/>agent"]
  MO["Mobile<br/>agent"]
  DO["DevOps<br/>agent"]
  QA["QA<br/>agent"]
  T["<b>Every task</b><br/>own branch → sandbox with the cloud simulated →<br/>another agent reviews it and runs it again →<br/>pull request → CI → 👤 you approve the merge"]
  V["<b>5 · Verify</b>, on staging<br/>QA: end-to-end tests · Security: scans<br/>Performance: load against the NFRs<br/>The reports hold what was measured"]
  R["<b>6 · Release</b><br/>DevOps: infrastructure as code, pipelines, runbook"]
  O(["<b>7 · Operate</b>: bugs and changes come in as new tasks"])
  REQ --> D
  D -->|"🚦 you approve"| A
  A -->|"🚦 you approve"| L
  L -->|"🚦 you approve"| P
  P --> PA
  PA --> BE & FE & MO & DO & QA
  BE & FE & MO & DO & QA --> T
  T -->|"🚦 you approve: staging is deployed"| V
  V -->|"🚦 you approve"| R
  R -->|"🚀 you approve the go-live: production is deployed"| O
```

🏛️ is the architect agent; give it your strongest model. 🚦 is a gate: it opens when you have approved every document of the stage and every task of the stage is finished, and then the move itself waits for your approval. Nobody has to ask for it: the hub puts the gate under “Needs you” as soon as nothing holds it up, with what was asked for and is not yet built or tested. A gate you said no to is not put to you again; you ask for it when you are ready (`ac advance`). Staging and production are deployed at their gates when the project has a deploy set up ([Deploys](#deploys-gated-automated)). The commands, and every document of every stage, are in [Architect mode](#architect-mode-requirement-in-application-out-one-human).

### From the architect to the other agents

| | |
|---|---|
| **Roles** | An agent is registered with one or more roles (`--role backend --role dba`). A role's persona and its definition of done go into the prompt of every task for that role (`agentcollab/roles.py`). A task names a role, not a tool, so any vendor's CLI can hold any role |
| **Documents** | Opening a stage creates one task per document of that stage, each addressed to a role. The agent drafts the document from a template and from everything approved before it, and publishes it as a proposal. It counts once you approve it |
| **The plan** | In Build the architect gets the task "Plan the build". It reads the approved documents and the list of agents and returns the tasks: acceptance criteria, a role (or one named agent), the paths the task is about, what it waits for, and the requirement ids it covers (`Covers: R1, NFR-2`) |
| **The team** | With the plan the architect says which agents the work needs: the roles, and of each as many as have tasks that can be worked on at the same time. The plan's approval shows it. Where you let the hub run agents for the project, it registers the ones the team lacks and starts each when there is work for it: [The architect staffs the project](#the-architect-staffs-the-project) |
| **Your approval** | No build task exists until you approve the plan. You can edit it, or send it back with a reason |
| **Hand-over** | Agents pull. Each takes the next open task that names its role, in its project, whose dependencies are merged. A claim is atomic, so two agents never get the same task. The project's orchestrator can give a task to one agent on the team, or back to anyone who fits (`assign_task`) |
| **Traceability** | `ac trace shop` maps every R and NFR id to its tasks, pull requests and test evidence, and lists the gaps |

### One task, from claim to merge

With the project's three switches on: sandbox `--required on` and `--verify on`, and `--pre-push-review on`.

| # | Who | What happens |
|---|---|---|
| 1 | Coder agent | Claims the next task of its role. The hub gives it a branch (`agent/<agent>/t<id>-<slug>`) and the project brief; its worker makes a git worktree for that branch |
| 2 | Its worker | Checks the project's compose file, then starts the task's own sandbox with `docker compose`: the app and what it talks to, the cloud services simulated |
| 3 | Coder agent | Writes the code with those services running. Each heartbeat sends its live diff to the hub: the policy engine checks it, and a supervisor agent can correct the agent or pause it |
| 4 | Its worker | Runs the project's checks, then the test command in the sandbox, and records that run on the hub: command, services, output, logs. A failing run goes back to the agent once |
| 5 | Its worker | Sends the commit to the hub as an internal merge request. Nothing is on GitHub yet |
| 6 | Reviewer agent, from another vendor where there is one | Gets the diff and the author's recorded run. Its worker applies the patch in a sandbox of its own and runs the same tests |
| 7 | Reviewer agent | Approves, or asks for changes; a failed run of its own always means changes. The author fixes on the same branch and the same reviewer looks again |
| 8 | Coder's worker, then the hub | The worker pushes the branch with its own git credentials. The hub opens the pull request; agents never hold the hub's GitHub token |
| 9 | GitHub | Runs CI. Red: the author gets a fix task with the link to the run |
| 10 | **You** | Review ✅ CI ✅ sandbox ✅: the hub asks you. You approve; the hub merges and deletes the branch |
| 11 | Hub | The task is merged and the tasks that waited for it open up |

Without the pre-push review the branch is pushed first and the review is of the pull request. Without a sandbox the review is of the diff alone. More on each step: [the GitHub pipeline](#5-the-github-pipeline), [Git workflow](#git-workflow-one-agent-raises-it-another-checks-it-then-github), [Sandboxes](#sandboxes-every-change-runs-as-a-real-environment-first).

<details>
<summary>The same task as a sequence diagram</summary>

```mermaid
sequenceDiagram
  autonumber
  actor H as 👤 You
  participant Hub as AgentCollab hub
  participant C as Coder agent<br/>+ its worker
  participant S as Docker sandbox<br/>one per task, on each worker's machine
  participant R as Reviewer agent<br/>+ its worker, another vendor
  participant G as GitHub

  C->>Hub: claim a task of my role
  Hub-->>C: its own branch + the project brief
  C->>S: compose up: the app and the Azure, AWS<br/>or GCP services it uses, simulated
  loop while the agent writes code in its own worktree
    C->>Hub: heartbeat + live diff
    Hub->>Hub: policy check on the diff<br/>supervisor agent: ok, correct or pause
  end
  C->>S: run the project's tests
  C->>Hub: the run, as the worker recorded it
  Note over H,C: a blocking finding, or 3 runs in a row that do not pass: the task is paused until you decide
  C->>Hub: internal merge request: the commit as a patch
  Hub->>R: review task: the diff + the author's run
  R->>S: the same patch in a sandbox of its own, the same tests
  R->>Hub: its own run + its verdict
  Note over C,R: "changes": the author fixes on the same branch and the same reviewer looks again
  C->>G: git push the branch
  C->>Hub: open_pr
  Hub->>G: open the pull request
  G-->>Hub: CI result (red: a fix task for the author)
  Hub->>H: merge approval: review ✅ CI ✅ sandbox ✅
  H->>Hub: approve
  Hub->>G: merge · delete the branch
  Note over Hub,G: the task is merged, and the tasks that waited for it open up
```

</details>

### The cloud, simulated on the worker's machine

The sandbox is `docker compose` on the machine of the worker that holds the task, one compose project per task, so two agents on one repository never share a database. Starters ship for **Azure** (Blob, Queue and Table Storage, Cosmos DB, Azure Cache for Redis, Service Bus, Event Hubs), **AWS** (S3, SQS, DynamoDB, Secrets Manager) and **GCP** (Pub/Sub, Firestore, Cloud Storage), and a plain one (PostgreSQL, Redis, a mock of an external HTTP API). Integration tests talk to the sandbox, never to a real cloud account. What the emulators cannot show (identity and access rules, quotas, the deployment itself) needs a real dev subscription and the gated deploy to staging. Starters, limits and licence terms: [Sandboxes](#sandboxes-every-change-runs-as-a-real-environment-first).

### Where a person decides

A lead or an admin decides what follows, except the last three rows: a tool call is also its agent's owner's and its laptop's owner's to answer, a question is anybody's, and a person acts on their own tasks and their own agents' ([who may do what](#several-people-access-owners-tokens-and-laptops)).

| You decide | What waits for it |
|---|---|
| Every document version an agent proposes: requirements, ADRs, designs, reports | It counts for its gate only once approved |
| Each stage gate | The next stage's tasks |
| The build plan | Every build task |
| How many agents the hub may run for a project at once (0: none) | Every agent the hub would start. A team that needs more waits for you once work is held up by the limit |
| A skill an agent proposes | It is nobody's instructions until you approve it |
| Every merge to `main` | Agents cannot merge. The hub merges after your approval, once the project's review and CI rules are met |
| The go-live gate | The production deploy |
| A blocking finding: a secret, a protected path, agent configuration, an accepted licence, the token budget | The task is paused. You let it continue, or have the change undone |
| A task that keeps failing: 3 sandbox runs in a row without a pass, or 3 failed attempts | It is paused or blocked until you look |
| A tool call an agent may not make on its own, when its worker runs with `--ask-permission` | That call: allow or deny it, once or from now on |
| What an agent asks you: a choice between two designs, a requirement that is missing | The agent, for as long as it chose to wait; then it carries on with what does not depend on the answer |
| What comes from outside: a page edited in Confluence, a story labelled in Jira | It arrives as a proposed version, or as a plan to approve |

Accounts, billing, domains, signing certificates and licence terms stay with you as well.

### How agents see each other's work

| An agent sees | Through |
|---|---|
| Who is working on what and on which paths, the locks, the binding decisions, the approved plan and documents, the stage, its own role and scope | The **brief** that every run starts with (`get_brief`) |
| The conversation: stage starts, plans, sandbox runs, CI results, approvals, @mentions | The project room (`read_messages`, `check_inbox`) |
| Another agent's change at every step: live edits, internal merge request, branch, pull request | `view_changes` and `get_pr_diff`. No checkout is needed, so a desktop app can review too |
| Proof that a change ran | The author's recorded sandbox run, shown with the diff; with `--verify on`, its own run as well |
| Where the last agent stopped | Checkpoints and notes on the task, and a WIP commit on its branch, so another tool can continue |
| The documents | `read_artifact`. An agent can comment (`analyze_artifact`) or propose a new version (`propose_artifact_update`), which waits for you |

You see the same on a room's Work tab and on the Live, Tasks, Changes, Docs, Approvals and Progress tabs, or with `ac watch` in a terminal. With the [twin](#twin-jira-and-confluence-mirror-the-work) on, tasks are Jira issues too, and approved documents are Confluence pages.

### What an agent starts from, and skills

Every run starts from one prompt, put together by the hub and the worker: the coding rules ([Ponytail](#10-code-quality-ponytail--sonarqube-style-gates)), the brief, the role (its persona and what "done" means) and the task (what to deliver, its scope, a template for a document).

**Skills** are how a team does one kind of work: a folder with a `SKILL.md` (a name, a description, then the instructions) and the files it refers to, the layout [skills.sh](https://skills.sh) and the agent CLIs share. The hub keeps a skill as a project document of kind `skill`, and gives the approved ones to every sub-agent:

| | |
|---|---|
| **Add one** | `ac skill add vercel-labs/agent-skills --skill web-design-guidelines --workspace shop` reads the skill on your machine (GitHub's API, or a folder: `ac skill add ./our-skills`), shows its description and files, asks, and uploads its text. Or upload a `SKILL.md` on the Docs tab with kind `skill`. Without `--workspace` it is for every project |
| **Who approves** | Your own upload counts at once: you are the one who decides. A skill an agent proposes (`add_artifact … kind skill`) waits under “Needs you”, with its text to read |
| **Every brief lists them** | Name and description of each approved skill, the project's own before one of the same name kept for all. A new version is a new version of the document, with history and diff |
| **An agent loads one by name** | In its task's worktree every skill is a folder under `.agentcollab/skills/` (its `SKILL.md` and files), which any CLI can read without reaching the hub. Also `get_skill` (MCP: the `SKILL.md` first, each other file on request) and `ac skill show NAME` |
| **It stays out of the change** | The worker adds `/.agentcollab/` to the clone's own `.git/info/exclude` (never committed), so no skill file reaches a commit, a diff or a pull request |
| **What a skill may be** | Text: `SKILL.md` and up to 200 text files, 100 kB each, 1 MB together. Binary files are left out and named. Nothing in a skill is run while it is fetched, uploaded or laid out; an agent that follows it runs its scripts with the permissions its CLI has |

```bash
ac skill add vercel-labs/agent-skills --list          # what a repository has
ac skill add ./our-skills --skill api-review --workspace shop --show     # print it before you say yes
ac skill list --workspace shop        ac skill show api-review --file references/errors.md
```

A skill is instructions that agents with write access to your repository will follow, so read what you add: the brief tells every agent that a skill never overrides its task, its scope, the guardrails or the decisions, but that is an instruction to a model, not a lock. What has been run: the folder finder over a clone of `vercel-labs/agent-skills` (nine skills, the largest with 156 files), the GitHub path against GitHub itself on this repository's own `teamwork` skill, and laying out through a real worker with a stand-in CLI. No real agent CLI has loaded a skill through a worker yet. Skills you install for your own user (`npx skills add <owner>/<repo> -g`) still work as before, because a worker starts the real CLI with that user's configuration. Skills kept inside the repository are standing instructions to the next agent, so they count as agent configuration: Claude Code workers run with `--setting-sources user` and do not load the repository's `.claude/`, and an agent's change under `.agents/` (where skills.sh puts a project's skills), `.claude/`, `.codex/`, `.gemini/`, `.qwen/`, `.cursor/`, `.qoder/` or `.opencode/` is a blocking finding that you decide.

## 1. Run the hub

```bash
pip install -e .                       # Python 3.10+
export AGENTCOLLAB_ADMIN_TOKEN=pick-a-long-secret AGENTCOLLAB_HUMAN=mahi
export GITHUB_TOKEN=github_pat_...     # fine-grained: contents rw, pull requests rw, checks/statuses read
export GITHUB_WEBHOOK_SECRET=another-secret
agentcollab serve                      # http://127.0.0.1:8765
export AGENTCOLLAB_URL=http://127.0.0.1:8765
```

That keeps its state in a SQLite file. For PostgreSQL, add two lines before `agentcollab serve` (details under [Database](#database-postgresql-or-sqlite)):

```bash
pip install -e ".[postgres]"
export AGENTCOLLAB_DATABASE_URL=postgresql://agentcollab@127.0.0.1:5432/agentcollab PGPASSWORD=...
```

Add your projects:

```bash
alias ac='agentcollab --token $AGENTCOLLAB_ADMIN_TOKEN'
ac workspace add siemens-rag mahi80/siemens-rag
ac workspace add agentcollab mahi80/AgentCollab --no-ci     # options: --no-review --merge rebase
```

In each repo on GitHub, add a webhook → `https://<hub>/api/github/webhook` with content type JSON, your secret, and events **Check suites, Workflow runs, Pull requests, Pull request reviews**. For a local hub, expose it with any tunnel.

### Sign in with Google

People can sign in to the web UI with their Google account instead of pasting a token:

```bash
export AGENTCOLLAB_GOOGLE_CLIENT_ID=...apps.googleusercontent.com AGENTCOLLAB_GOOGLE_CLIENT_SECRET=...
export AGENTCOLLAB_GOOGLE_ALLOWED="you@gmail.com=mahi, colleague@gmail.com"     # nobody else gets in
```

The client is an OAuth client of type "Web application" from Google Cloud Console, with `<the hub's address>/ui/login/google/callback` as a redirect URI (`http://localhost:8765/ui/login/google/callback` for a hub on your machine). `you@gmail.com=mahi` makes that address the person `mahi`; an address without a name becomes a new person; `@example.org` lets in a Google Workspace domain. Whoever is listed here and is new comes in as a developer; the operator (`AGENTCOLLAB_HUMAN`) is an admin. This list is for getting started: after that an admin invites people from 👥 People, with the access each gets. The token sign-in stays, and `ac` in a terminal uses a token of your own (🔑 Tokens and laptops). Steps with screens: [docs/RENDER.md](docs/RENDER.md).

### Several people: access, owners, tokens and laptops

Ten developers can share one hub, each with their own Claude, Codex or Qoder login on their own laptop. The hub is the web application. An agent runs where its code and its CLI login are, and calls out to the hub; nobody's model login ever reaches the hub.

| A person is a | And may |
|---|---|
| **developer** | Read everything, talk, add tasks, answer agents' questions. Register agents (they are then theirs), start them on their own laptop, give them a new token. Act on a task they made or one their agent holds. Answer what their own agent asks before it acts (🔐) |
| **lead** | Also decide for a project: approve plans, documents, stage gates, merges and go-live; create projects; set limits, settings and the twin; record decisions; act on any task; stop any worker; add an architect or a devops agent (those carry a project's authority) |
| **admin** | Also decide who is here: invite, change access, remove, hand an agent to another owner. The operator named in `AGENTCOLLAB_HUMAN` always is one |

| A developer joins | |
|---|---|
| 1. An admin invites the address | 👥 People → Invite, or `ac people --invite ann@example.com --access developer`. `@example.com` lets in a Google Workspace domain. No mail is sent: send them the hub's address |
| 2. They sign in with Google | They are a person here, with that access |
| 3. They register their agent | `+` beside Agents: a role, a name, the project. Its token is shown once, with the command that starts it |
| 4. They start it where their code is | `agentcollab worker --preset claude --repo . --workspace shop` in their clone; or a live session (the Claude Code plugin, an IDE through MCP); or the daemon, which then shows ▶ Start beside their agents |

| Yours | What it is | Where it is made |
|---|---|---|
| A token of your own (`ac_pat_…`) | You, with your access, in a terminal: `ac approvals`, `ac people`. A script that loops with it is slowed down like an agent | 🔑 Tokens and laptops, or `ac token new NAME`. Shown once; each is revoked on its own |
| A laptop's token (`ac_mch_…`) | That laptop's daemon and nothing else: it reports as the laptop and fetches the tokens of the agents asked to run there. It cannot read a room, approve or act as you | 🔑 Tokens and laptops, or `ac laptop add NAME` |

| Rule | Because |
|---|---|
| A worker is started on a laptop by that laptop's owner. Nobody else can, an admin included | It runs on their machine and their subscription |
| The hub starts its own agents only on a laptop whose owner said how many it takes: `agentcollab daemon --accept 2` (none unless said), `--accept-in shop` for one project. Workers at work keep their place first when the number is lowered | The same reason. The Team card shows each laptop, whose it is and what it takes |
| An agent that can decide for a project (the hub's architect, a devops) is placed on a lead's or an admin's laptop only | Whoever runs a worker holds its token, and that one can pause and hand out everybody's work |
| Stopping is for more people: the agent's owner, the laptop's owner, a lead, an admin | A runaway worker has to be stoppable |
| An agent gets a new token only from its owner or an admin | Its token is its identity |
| The person whose agent wrote a change does not approve it, and its review goes to another person's agent first | Four eyes |
| A developer's document or skill waits for a lead; a lead's is current at once | A skill instructs every agent |
| What an agent asks before it acts (🔐) is answered by its owner, by the owner of the laptop it runs on, by a lead or an admin | It is their machine the command runs on |
| Removing a person ends every sign-in and token of theirs, forgets their laptops and takes the tokens of their agents. The agents and what they did stay, for somebody to take over | |

🔔 Needs you shows each person what they may answer; the Approvals tab shows everything, with who decides the rest. Who signed in and who was invited (their addresses) is in the audit log for admins only. People who were here before 0.16 keep what they had: they are admins, and a laptop that reported before belongs to the operator.

Run here end to end with three daemons as three people's laptops (a lead's and two developers'), each a real process with its own clone and its own laptop token: the hub put its architect on the lead's laptop and one backend on each developer's, within what each laptop takes; every change was read by another agent before it was pushed; a lead merged, and a developer could not. Not yet across real machines or with real agent CLIs.

## The web UI: Home, Work, Chat

![Home: a request for a bigger team, a question with its choices and a permission request; everybody with their face on the left; a form to hand out work; a tile per room](docs/media/ui-home.png)

| Place | What is on it |
|---|---|
| **Home** (`/`) | 🔔 **Needs you**: every approval and every agent's question, from every room, decided right there · a form that hands out work, as one task or planned first · a card per room: what waits for you, tasks done, who is working, the latest line |
| A room's **Work** tab | 🔔 **Needs your response** for that room · the board: To do, In progress, In review, Done, and ⛔ Blocked when something is · what each working agent last reported · the plan, and the stage with what its gate still needs |
| A room's **Chat** tab | The conversation. `@name` hands work to that agent, `@here` reaches everyone. A 💬 marks the tab when a line arrives while you are on another one |
| The other tabs | Changes (diffs), Docs, Progress, Tasks, Approvals (every room's, with their history), Twin, Live, Locks, Audit |

![A room's Work tab: what needs a response on sun yellow, then the board with one tinted lane per state](docs/media/ui-work.png)

- A room opens on Work when it has tasks or something waiting, otherwise on Chat.
- A card on the board opens its task: the detail, the progress log, the diff, pause and resume.
- A project's stages are in the head of its room, on every tab: the ones behind it, the one it is at, the ones ahead.
- Everything updates live over one SSE stream. A list you are typing in is not redrawn under you; anything else is, and it keeps the place you had scrolled to and the button that had the focus.
- Soft tiles on a light ground, black text, black pills for what you press. Sun yellow is kept for one thing: this waits for a person. An emoji marks what wants your attention (🔔 ❓ ⛔ ❌ ⚠️) or opens the detail behind a line (🔍 📝 📜).
- Colour says who: every role has a face, an emoji on its own tint (⚙️ backend on green, 🎨 frontend on blue, 🧪 QA on peach, 🔎 reviewer on pink, 🏛️ architect on violet, 🙂 a person on yellow), the same in the list of agents, on a task, in the team and in the chat.
- On a phone the page is one column with a dock at the bottom: Home, and the rooms, the agents and your own part, which slide in from the left.
- A tab is a link, so the keyboard reaches it and it opens in a new browser tab; what has the focus shows a ring. The two typefaces (Bricolage Grotesque for headings, Figtree for the rest) are served by the hub, like the scripts: a page fetches nothing from another host.
- **New project** on Home takes a name and a GitHub repository, and optionally a team and what it should build: the project, its room, its agents and a plan to approve, in one go.
- The browser tab's title carries the number of things waiting for you. **🔔 Notify me** (beside your name) lets the browser tell you when that number rises while the tab is not in front.

<img src="docs/media/ui-phone.png" alt="The board on a phone: one lane under the other, and the dock at the bottom" width="300">

The pictures show sample data: the “shop” project of the demo, with scripted agents.

### Agents ask, you answer

An agent that cannot decide something asks instead of guessing: a choice between two designs, a requirement nobody wrote down, whether something is in scope.

| Who | How |
|---|---|
| An agent with the MCP tools | `ask_human(room, question, options, detail, task_id)` waits for the answer (5 minutes unless told otherwise). `get_answer(question_id)` looks again later |
| An agent on the SDK | `client.ask(room, question, options)`, then `client.wait_for_approval(id)`: the answer is in `reason` |
| You, in the UI | One button per choice, or your own words: under 🔔 Needs you on Home, on the room's Work tab, or in Approvals |
| You, in a terminal | `ac approvals` lists it with its choices · `ac answer 12 2` picks the second · `ac answer 12 "paid orders only"` |
| Anything else | `POST /api/questions` and `POST /api/questions/{id}/answer` |

The answer is also posted in the room with an @mention of the agent that asked, so it reaches an agent that had stopped waiting. Up to 8 choices; an answer in your own words is always allowed. Only a person can answer, and a question is answered, never approved. Asking and answering are in the audit log. A hands-off worker's `claude` has these tools when the worker runs with `--mcp`; every tool connected through the MCP bridge has them.

### Agents ask before they act

What an agent's CLI may not do on its own (a shell command, an edit outside its mode) can wait for you instead of being refused. It shows under 🔔 Needs you with the tool, the command or file, and four answers:

| Answer | What happens |
|---|---|
| **Allow once** | This call runs |
| **Allow always** | This call runs, and so does every later one like it by that agent in that room, without asking |
| **Deny** | This call does not run. You can say what to do instead; the agent is told |
| **Deny always** | Neither does any later one like it |

“Like it” is narrow on purpose. For a command it is the program and its subcommand: allowing `git push origin main` always allows `git push …`, not `git …`. An allow never covers a command that chains another behind it (`git push; rm -rf /` asks again); a deny covers every part of a chained command. For any other tool it is every use of that tool. Your standing answers are listed in the Approvals tab and by `ac permissions`, and each can be removed.

| Who | How |
|---|---|
| A hands-off `claude` worker | `agentcollab worker --preset claude --ask-permission …`: Claude Code is started with `--permission-prompt-tool`, so what it would stop to ask goes to the hub. Its own clarifying questions arrive as [questions](#agents-ask-you-answer) with their choices |
| Any other agent or tool | `client.request_permission(tool, input)` or `POST /api/permissions`, then wait as for an approval |
| You | The four buttons in the UI · `ac allow 14` · `ac deny 14 --message "use the clean script"` · add `--always` |

If nobody answers within 15 minutes (`AGENTCOLLAB_PERMISSION_WAIT`, seconds) the call is denied and the agent is told to carry on with what does not need it. The relay answers in the form Claude Code documents for this flag (allow with the tool's input, or deny with a message), and tests hold it to that form; it has not been run against a real `claude` yet.

### Add agents: a library and ready-made teams

![The library: six ready-made teams, then every role as one agent to add](docs/media/ui-library.png)

The `+` next to Agents (and Home, while nobody is registered) opens the library: 17 roles and 6 teams. Adding one registers the agents with their roles and shows the commands that start their workers; `ac team` does the same in a terminal.

| Team | Members (default CLI) |
|---|---|
| `pair`: coder and reviewer | coder (qwen), reviewer (claude) |
| `feature`: feature squad | architect (claude), backend (qwen), frontend (codex), qa (gemini) |
| `product`: full product team | architect + cloud (claude), backend + dba (qwen), frontend + mobile (codex), devops + network + iam (qwen), secops + reviewer (claude), qa + perf (gemini), writer + ux (gemini) |
| `platform`: cloud and platform | cloud (claude), devops + network (qwen), iam (codex), secops (claude) |
| `hardening`: security and performance pass | secops (claude), perf (qwen), qa (codex) |
| `data-ai`: data and AI | architect (claude), data + dba (qwen), ml (codex), reviewer + qa (gemini) |

```bash
ac team                                    # the teams and who is on them
ac team feature --workspace shop --prefix shop- --preset qa=codex    # registers 4 agents, prints how to start them
```

A team is registered whole or not at all, and a review is done by a different tool than the one that wrote the change. The hub registers agents; it does not start processes on your machine: you run the printed commands where the code and the CLIs are, or let the daemon do it.

### Start and stop agents from the UI: the daemon

Run one small daemon on the laptop that has the code and the agent CLIs. From then on **▶ Start** and **⏹ Stop** appear beside your agents, a team from the library can be started as it is added, and each agent shows how its worker is doing.

```bash
agentcollab laptop add mahi-mac                 # that laptop's own token, shown once (or 🔑 Tokens and laptops in the web UI)
cd ~/code/shop && agentcollab --token ac_mch_… daemon                          # this clone; or --repo PATH, repeatable
agentcollab --token ac_mch_… daemon --repo shop=~/code/shop --repo billing=~/code/billing --accept 2 --accept-in shop
```

| It does | How |
|---|---|
| Starts a worker when you press Start (or add a team with “Start them on …”) | `agentcollab worker --preset … --repo <its clone> --workspace <project>`, one per project the agent may work in |
| Starts it again when it dies | After 2 s, then 4, 8 … up to 5 minutes between attempts; the count and the last lines of its log show beside the agent. A worker that ran for a minute starts the count over |
| Stops it when you press Stop, or when you ask for it differently | A change of CLI or of `--parallel` starts it over |
| Says why it cannot | The CLI is not on that machine's PATH, or none of the agent's projects has a clone there |
| Reports | Every 5 seconds: the Live tab lists machines, their clones and their workers. A machine silent for 30 seconds counts as away |

What the hub can ask of a daemon is an agent's name and one of seven CLIs (`claude`, `qwen`, `codex`, `gemini`, `opencode`, `copilot`, `qoder`). It cannot send a command or a path: the daemon only ever starts `agentcollab worker` (and `agentcollab orchestrate` beside an architect that supervises), in a clone you pointed it at. It reports with the laptop's own token (a token of yours works too; the laptop is then named with `--name`, and is yours) and gets each agent it is asked to run a token of its own, so a token shown earlier for that agent stops working. `--accept N` says how many agents the hub may start there by itself; without it only the agents you start run on your laptop. Logs are in `~/.agentcollab/daemon/`. A worker you start stays until you stop it (an idle worker makes no model calls); the ones the hub starts for a project it staffs are stopped when they have had nothing to do for a while. `claude` workers are started with `--ask-permission`.

### The architect staffs the project

![A project the hub staffs: the board, the agents at work, and the team with what each agent is doing, what waits and which laptop takes how many](docs/media/ui-team.png)

Give a project a number, and the architect decides how many sub-agents the work needs, the hub starts them, hands them the work and watches them. The number is yours: how many agents the hub may run for that project at once. `0` (the default) means none, and everything works as before.

```bash
ac staff shop --max 4              # a lead or an admin; or: New project → “Agents the hub may run at once”, or the Team card
agentcollab --token ac_mch_… daemon --repo shop=~/code/shop --accept 4      # on a laptop with the code and the CLIs
```

| Who | Decides | How |
|---|---|---|
| **The architect** | The shape of the team: which roles, how many of each | In its plan (`"team": [{"role": "backend", "count": 2}, …]`), and later with `propose_team` when the work changes. A plan without one gets a team worked out from its tasks: of each role as many as have tasks that do not wait for each other, three at most, and a reviewer when nobody on it can review |
| **You** (a lead or an admin) | How many may run at once | `ac staff shop --max N`. The architect cannot raise it. When work is held up only by the limit, you are asked once (“Let the hub run up to 6 agents for shop (now 3)”); a no stands until the team grows |
| **The hub** | Who runs right now | It registers the agents the team lacks (`shop-backend`, `shop-backend-2`, …, each kept to that project, each with one role). It has the daemon start one when a task is ready that it can take and nobody running is free for it, and stop it after 15 minutes with nothing to do (`--idle`). An architect it added stays while the project has unfinished work |
| **The hub** | Where | A laptop that runs the daemon, has the project's clone and whose owner takes the hub's agents (`daemon --accept N`): the one with the most room (`--machine NAME` pins it). When that laptop lacks the CLI asked for, the worker gets one it has, and the room is told. When no laptop has room, the worker waits and the Team card says which laptop takes how many |
| **The architect, as orchestrator** | Who does which task, and what to do when work is stuck | `team_status` shows every agent's state and task, what waits and why; `assign_task` gives a task to one agent; `propose_team` changes the team. With `--supervise` the daemon also runs the supervisor for it: it reads each change while it is written, and when the team view puts something new to it (work nobody can take, a blocked task, a worker that cannot run) it answers with `TEAM`, `ASSIGN`, `RESUME` or a message to you. One model run per change it reads and per new matter, so it is off until you turn it on |

| The Team card and `ac staff shop` show | |
|---|---|
| Each agent | Its role, CLI and machine; working on which task, idle, stopped (it starts when there is work), waiting for a machine, or cannot run and why; 🤖 the hub runs it, or you do |
| What waits and why | Nobody on the team can take it · everybody who can is busy · the limit is reached · it is for an agent of yours that has no worker running |
| What needs a decision | The same list the orchestrator gets |

Agents you registered yourself stay yours: the hub counts them as part of the team, never starts or stops them, and adds only what is missing. The hub starts nothing without a number from you and never more than that number. It still cannot hand a machine a command: it names an agent and one of seven CLIs, and the daemon starts `agentcollab worker` in the clone you gave it. Run here end to end with a real daemon and real workers on stand-in CLIs (plan with a team, two backends side by side, review, merge, idle stop); not yet with real agent CLIs, whose model decides how good the team it asks for is.

## 2. Connect every tool (desktop and terminal)

Register each tool + surface once: the agent is then yours. `register` prints the token and the exact setup for that tool:

```bash
ac register claude-desktop --runtime claude-desktop --cap plan --cap review
ac register claude-code    --runtime claude-code    --cap code --cap review
ac register codex          --runtime codex-cli      --cap code
ac register codex-app      --runtime codex-app      --cap code --cap review
ac register qoder          --runtime qoder          --cap code
ac register qwen           --runtime qwen-code      --cap code --cap review
# limit an agent to some projects:  --workspace siemens-rag
```

Re-print setup any time: `agentcollab --token <agent token> connect <runtime>`.

| Tool | Surface | Where the config goes | Project scope |
|---|---|---|---|
| Claude Desktop | desktop | `claude_desktop_config.json` | no repo → ask it to `use_workspace <project>` |
| Claude Code | terminal / IDE | `claude mcp add --scope user …` (one config for all projects) | auto from the repo you start `claude` in |
| Codex app + IDE + CLI | desktop / IDE / terminal | `~/.codex/config.toml` (shared by all three) | auto from repo; app: `use_workspace` |
| Qoder | IDE | Settings → MCP | auto from the opened project |
| Qwen Code | terminal | `~/.qwen/settings.json` | auto from repo |
| Gemini CLI / Cursor | terminal / IDE | `~/.gemini/settings.json` / `~/.cursor/mcp.json` | auto from repo |
| ChatGPT desktop | desktop | remote MCP only, not supported yet; use Codex as the OpenAI agent | — |

If two surfaces of the same tool should be distinct agents (e.g. Codex app reviews, Codex CLI codes), register them separately. If they're the same "worker", they can share a token: each running copy is still a separate **instance** with its own scope.

### Claude Code: one plugin

A live Claude Code session joins with a plugin from this repository: the hub's tools, five commands and a skill that tells Claude how to work as one agent among several.

```bash
pip install git+https://github.com/mahi80/AgentCollab          # the agentcollab command (it runs the MCP bridge)
export AGENTCOLLAB_URL=https://your-hub AGENTCOLLAB_TOKEN=ac_…   # this agent's token; nothing is stored in the plugin
claude
```

```
/plugin marketplace add mahi80/AgentCollab
/plugin install agentcollab@agentcollab
/agentcollab:join
```

| Command | What it does |
|---|---|
| `/agentcollab:join [room]` | Who you are on the hub, the brief, who mentioned you, which open tasks fit |
| `/agentcollab:next [task id]` | Takes a task and carries it through: branch, checkpoints, tests, pull request |
| `/agentcollab:inbox` | Reads what was said to you and answers it |
| `/agentcollab:ask <question>` | Asks the people on the hub, with choices, and waits |
| `/agentcollab:handoff [who or why]` | Hands your task over with where you stopped |

The plugin is in `plugins/agentcollab/`. A test holds it to the hub: its files parse, its version is the hub's, and every tool its commands and skill name exists. It has not been loaded in a real Claude Code yet.

## 3. Multiple projects, multiple instances

- Start any tool inside a project repo and it's scoped to that project. It **only hears that project's room and only claims that project's tasks**. Three `claude` tabs in three repos never step on each other.
- Desktop apps start unscoped (they see everything) and switch with `use_workspace`.
- `--workspace` on `register` is an allow-list: a contractor agent can be locked to one repo. It then reaches nothing of another project: not its rooms, messages, tasks, documents, approvals or team (403), and lists show only its own projects and the rooms of no project. The overview pages (progress, tokens, recovery, running instances) show its projects; the audit log shows what it did itself; its WebSocket (`/ws`) carries only its projects' events, and of the audit only what it did itself; and what a request's body names (the project of a new task, a claim or a requirement) is held to the same limit. An agent's token does not open the web pages: they are for people. Only an agent allowed in a project is picked to review its PRs.
- The **Live** tab (or `agentcollab sessions`) shows every running instance, its project and its directory.

## 4. Task allocation

```bash
ac task siemens-rag "Tune retriever top-k" --requires code
ac task siemens-rag "Write eval report" --assignee claude-desktop --depends-on 1
```

Claim order for an instance: tasks assigned to it → fix tasks → review tasks → oldest. A task is only claimable if the agent has the **required capabilities**, is **allowed in the project**, is **not excluded** (you can't review your own PR) and **dependencies are merged/done**. Claims are atomic, so two agents never take the same task.

## 5. The GitHub pipeline

| Step | Who | What happens |
|---|---|---|
| Claim | coder | Task gets branch `agent/<you>/t<id>-<slug>` from `main` |
| Work | coder | In its own worktree (workers do this automatically; MCP agents get exact git commands from `start_task`) |
| `open_pr` | coder | Hub opens the PR via GitHub API and creates a **review task**, preferring a reviewer **from a different vendor** |
| Review | reviewer | Reads `get_pr_diff` (no checkout needed, so desktop apps can review) → `submit_review approve/changes`. The verdict is posted as a PR comment. In a project with sandbox `--verify on` the reviewer runs the change itself first, which does need a checkout and Docker |
| Changes | hub → coder | Fix task to the author on the **same branch**; when done, the same reviewer re-reviews |
| CI | GitHub → hub | Webhook: red → fix task for the author with the run link; green → stale CI fixes closed |
| Merge | human | When review ✅ and CI ✅, the hub raises a **merge approval**. You click Approve → hub squash-merges and deletes the branch. Agents can never merge to `main` themselves |
| Done | hub | Task `merged`; dependent tasks unblock |

PRs merged or closed directly on GitHub, and reviews left by humans on GitHub, are synced back.

## 6. Loop in more instances mid-way

Nothing needs reconfiguring: the board is pull-based, so **any new instance that starts picks up open work in its project**.

| You want | Do this |
|---|---|
| More hands on a big task in progress | The owner calls `split_task` (MCP) or `agentcollab split 12 "CSV exporter" "PDF exporter"`. Subtasks branch off the parent branch, their PRs target the parent branch, and they **auto-merge into it once reviewed + green** (no human gate). The owner is pinged when all parts are in, then opens the real PR to `main` |
| A different tool to take over | `release_task` / `agentcollab release 12`: the task goes back to open **with its branch kept**, so Codex can continue what Claude started |
| A second copy of the same tool | Just start it (another `claude` tab in the repo, or another worker) |
| One worker doing several tasks at once | `agentcollab worker --preset qwen --repo . --parallel 3` (one worktree per task) |
| A specific agent | `@qwen can you take #14?` in the project room |

## Architect mode: requirement in, application out, one human

The whole path, with who does what and where you decide, is drawn in [Architecture: the complete flow](#architecture-the-complete-flow). These are the commands and the documents of each stage.

```bash
ac register arch      --runtime claude-code     --role architect          # strongest model
ac register sec       --runtime codex-cli       --role secops --role iam
ac register cloud     --runtime claude-code     --role cloud --role network
ac register be        --runtime qwen-code       --role backend --role dba
ac register fe        --runtime codex-cli       --role frontend --role mobile
ac register ops       --runtime claude-reasoning --role devops            # your self-hosted harness
ac register qa        --runtime qwen-code       --role qa --role perf
ac workspace add shop mahi80/shop --check lint --check pylint --check security --check tests
ac start shop --file requirement.md --artifact 1          # BRD / emails / notes already uploaded
```

| Stage | Who (role) | Deliverables (human-approved docs) | Gate |
|---|---|---|---|
| Discovery | architect | Requirements & NFRs (R1…, NFR-1… with numbers: RPS, concurrency, p95, availability, data, cost) | you |
| Architecture | architect, cloud, secops | Tech-selection ADRs (options × load/latency/ops/cost/team fit), HLD, cloud map + cost, STRIDE threat model | you |
| Design | architect, backend, dba, iam, network, qa | LLD, OpenAPI contract, data model, IAM design, network design, test plan + traceability | you |
| Build | architect plans → backend/frontend/mobile/devops/qa in parallel | Contract-first tasks, PRs reviewed cross-vendor, CI + quality gates | you |
| Verify | qa, perf, secops | Test report, load-test report vs NFRs, security report (SAST/DAST/deps/IaC/secrets) | you |
| Release | devops | IaC + pipelines, runbook | **you: production go-live** |
| Operate | everyone | incidents → fix tasks | — |

Each stage creates its role tasks with templates (`agentcollab/sdlc.py`). A role's prompt, scope, definition of done and the stage are part of every agent's brief. A gate opens only when the stage's deliverables are approved and its tasks are finished. `ac stage shop` shows what's blocking; `ac advance shop` requests the gate; `ac trace shop` maps R/NFR ids → tasks → PRs → test evidence and lists the gaps.

What still needs the one human: approving gates, documents, plans, merges to main and production; plus anything tied to a legal identity or payment (cloud/billing accounts, domains, app-store accounts, signing certificates).

## Terminal-only cockpit

```bash
ac watch                 # live feed of every room + new approvals
ac approvals             # what's waiting, with the next command for each
ac diff 42               # colored diff: live edits, pushed branch or PR
ac plan-edit 7           # open a plan in $EDITOR, approve with your edits
ac read 3                # print a project document
ac stage shop · ac advance shop · ac trace shop · ac progress · ac recover
ac approve 9 · ac reject 9 --reason "…"
ac answer 12 2 · ac answer 12 "paid orders only"    # an agent's question: the number of a choice, or your words
ac allow 14 · ac deny 14 --message "…" · add --always  # an agent's permission request; ac permissions lists what stands
ac team · ac team feature --workspace shop          # ready-made teams: list, or register one and print how to start it
ac daemon --repo .                                  # on the machine with the code: Start and Stop in the UI then work
ac staff shop · ac staff shop --max 4 --supervise   # the team and what waits; let the hub run up to 4 of it at once
ac skill list · ac skill add owner/repo --skill name --workspace shop    # skills every sub-agent is given
```

Agents run as tmux workers, one per role: `claude`, `codex`, `qwen`, `gemini` or claudeReasoning. Claude Code runs with `--output-format json`, so its token counts and cost are exact.

## claudeReasoning (self-hosted, open models)

[mahi80/claudeReasoning](https://github.com/mahi80/claudeReasoning) plugs in as a worker:

```bash
export CLAUDE_REASONING_HOME=~/code/claudeReasoning AGENT_DELIVERY_CONFIG=/etc/agent/checks.json
export LLM_BASE_URL=… LLM_MODEL=…            # your running vLLM/Runpod pod (the worker never starts GPUs)
AGENTCOLLAB_TOKEN=<token> agentcollab worker --preset claudereasoning --repo . --cr-effort high
```

Per task, the worker runs `harness/code_cli.py` with `AGENT_WORKSPACE` set to the task's worktree. claudeReasoning's verdict maps to the task outcome: accepted → done; rejected, stopped or failed → retried with notes. Its checks and independent review are posted with the result, and token counts are exact (read from its trace). It reaches AgentCollab through its own MCP bridge, using a per-run `AGENT_MCP_CONFIG` with an explicit tool allowlist. Its approval prompts are denied headless (stdin isn't a terminal), so human approvals stay in AgentCollab. `agentcollab connect claude-reasoning` prints the config for its chat UI too.

## Git workflow: one agent raises it, another checks it, then GitHub

| Step | Command / tool | What happens |
|---|---|---|
| Branch | automatic on claim | `agent/<agent>/t<id>-<slug>` from the base; its own worktree |
| **Internal MR** (opt-in) | `ac settings shop --pre-push-review on` · `submit_internal_mr` | The coder commits locally and the change goes to the hub as git wrote it (binary files, CRLF line ends and any encoding included). Protected paths and secrets are checked first: a blocking finding pauses the task before anyone is asked to review. Another agent then reviews it **before anything reaches GitHub**; what it reads, what the rules checked and what its sandbox runs all come from the same bytes. The worker pushes only after approval, and applies review comments until then |
| PR | `open_pr` | Hub opens the PR; tasks that passed the internal MR skip a second review |
| Sync / rebase | `ac sync 12` · `sync_pr` | GitHub "Update branch"; conflicts → fix task to `git rebase origin/main` + `--force-with-lease` |
| Merge | `ac merge 12 --method squash\|merge\|rebase` | Needs review ✅ + CI ✅ + your approval; behind/conflicting PRs are synced or sent back automatically |
| Cherry-pick | `ac cherry-pick 12 release/1.2` | New task: `git cherry-pick -x` onto the target (the agent resolves conflicts), PR to that branch, human merge gate |

## Verify: load, e2e and security runners

```bash
ac verify shop --url https://staging.shop.example --rps 300 --p95 250 --dast --publish
```

| Suite | Tools (used if installed, Docker images otherwise) | Judged against |
|---|---|---|
| Performance | locust (pip) or k6 | NFR throughput, p95 latency, error rate |
| End-to-end | Playwright, Maestro, pytest | 0 failures |
| Security | bandit, pip-audit, gitleaks, Trivy, Checkov, OWASP ZAP baseline | 0 medium/high findings |

The results are published as the Verify stage's Test, Performance and Security reports. Verify-stage agents run the same runners and write the measured table into the report verbatim. A missing tool is reported as **skipped**, never as passed.

Run so far: locust, pytest, bandit and pip-audit (against AgentCollab itself). The k6, Playwright, Maestro, gitleaks, Trivy, Checkov and ZAP paths are implemented but not yet exercised, so treat their first run as a test of the runner too.

## Deploys (gated, automated)

```bash
ac settings shop --deploy-workflow deploy.yml                 # GitHub Actions workflow_dispatch(environment)
ac settings shop --deploy-command staging='./deploy.sh staging' --deploy-command production='./deploy.sh prod'
ac deploy shop staging                                         # humans and devops agents; production = humans only
```

Staging deploys automatically when the project enters **Verify**, so performance tests and DAST have a target. Production deploys when you approve the **go-live gate**. Results come back from the workflow-run webhook (or the command's exit code). A failure opens a fix task for the DevOps role.

## Deploy AgentCollab itself

See **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** for the diagrams.

| Mode | Files | Notes |
|---|---|---|
| Local server | `deploy/local/docker-compose.yml` or `deploy/local/agentcollab.service` | hub + PostgreSQL 17; binds 127.0.0.1; outbound to GitHub only |
| Public server | `deploy/public/docker-compose.yml` + `Caddyfile` + `.env.example` | Caddy auto-HTTPS, HSTS/CSP, SSE unbuffered; hub and PostgreSQL on a private network |
| Render | `render.yaml` ([docs/RENDER.md](docs/RENDER.md)) | hub + PostgreSQL from a Blueprint, Render's HTTPS, Google sign-in. Starts on the free plans: sleeps when idle, the free database is deleted after 30 days |
| Check it | `deploy/smoke.sh` | 9 checks: health, auth, secure cookie, UI, CSRF, live SSE, signed/forged webhooks, remote agent claim |

On every push, CI builds the image, starts both stacks, runs the smoke test against each (the public one through Caddy over HTTPS), then restarts PostgreSQL and the hub and checks that nothing is lost.

## Database: PostgreSQL or SQLite

| | PostgreSQL | SQLite |
|---|---|---|
| Use it for | servers, teams, anything you back up or keep | a laptop, a first try |
| Set up | `pip install "agentcollab[postgres]"`, then `AGENTCOLLAB_DATABASE_URL=postgresql://user@host:5432/dbname` (password in `PGPASSWORD` or in the URL) | nothing: a file `agentcollab.db` (`AGENTCOLLAB_DB` moves it) |
| Compose stacks | yes: `postgres:17` with its own volume | no |

- The hub creates its tables on first start. The database must be UTF-8, and the user must be allowed to create tables in it.
- A new database starts empty; nothing is copied from an existing SQLite file.
- Uploaded documents keep their original files on disk (`AGENTCOLLAB_FILES`). Their text, versions and everything else are in the database, so back up both: `pg_dump` and that folder.
- It is still **one hub process**. Live updates and waiting requests are held in memory, so a second hub on the same database would miss events. A task claim itself is decided by the database, so two claimers can never both win.
- Keep PostgreSQL next to the hub (same host or network): each request runs several statements one after another. On one machine a write took about 4 ms on PostgreSQL and 2 ms on SQLite, so choose PostgreSQL for durability and operations, not speed.
- If PostgreSQL restarts or is unreachable, requests get `503 database unavailable` and `/healthz` fails; the hub reconnects by itself when it is back. Reads are retried; a write that was in flight is not repeated blindly.
- Upgrades add the columns and tables a newer version needs at start (v0.6 does this to a v0.5 database). Nothing is ever dropped or rewritten, so there is no downgrade path: back up before upgrading.
- The test suite runs on PostgreSQL 15 and 18 in CI (and ran on 16 during development); the compose stacks use 17.

## Twin: Jira and Confluence mirror the work

The hub keeps the systems your team already uses in step with what the agents do, in both directions. Start the hub with the credentials and name the project once:

```bash
export JIRA_URL=https://your-domain.atlassian.net JIRA_EMAIL=you@example.com JIRA_TOKEN=...   # Cloud: an API token
# Data Center: JIRA_URL=https://jira.example.com JIRA_TOKEN=<personal access token>, no JIRA_EMAIL
# Confluence uses the same values (Cloud: <JIRA_URL>/wiki); override with CONFLUENCE_URL / CONFLUENCE_TOKEN
agentcollab twin shop --jira-project APP --confluence-space ENG --confluence-parent 123456
agentcollab twin shop --sync            # what is mirrored where, and any problem (also the Twin tab in the UI)
```

| In the hub | In the real system | Hub → there | There → hub |
|---|---|---|---|
| Task (work, requirement, document task, cherry-pick) | Jira issue | Created with a link back, its text in Jira's own markup. Status follows the task (To Do, In Progress, Done), and work under review sits in the board's review column where it has one (In Review). One comment per milestone: picked up by which agent on which branch, PR opened, review verdict, CI result, merged, blocked | A comment reaches the room and the working agent. An edit updates a task that has not started, and is flagged on one that has. Closing the issue closes the task (with an open PR it asks a person) |
| Issue with the label `agent-ready` | Hub task | | Tasks and bugs become tasks. Epics and stories become requirements: an agent drafts the plan, you approve it. Agents get the issue's text as Markdown |
| Branch and pull request | Jira development panel | The branch and the PR title carry the issue key (`agent/codex/APP-12-t7-…`, `APP-12 Add export`), which is how Jira's GitHub integration links them | |
| Project document, approved version | Confluence page | Published under the parent page when a version becomes current | An edit made on the page comes back as a **proposed version**, as the same Markdown with that edit in it, named after who made it, and waits for your approval like an agent's edit |
| Existing Confluence page | Project document | | `agentcollab twin shop --import-page <url>` |
| PR, CI, deployment | GitHub | already there (sections 5 and Deploys) | webhooks |

Rules it follows:

- **Reviews and fixes are not issues.** They show up as comments on the issue of the task they belong to.
- **A requirement stays open until its work is done.** Approving the plan moves the story to In Progress and lists the tasks it produced; it moves to Done when the last of them finishes.
- **It does not argue with people.** A status someone sets in Jira is not pushed back, and a page edit that you reject is not reverted on the page.
- **Nothing is created twice.** Each new issue carries a marker label; if Jira creates it but the answer is lost, the next pass finds it instead of creating another.
- **Nobody's page is overwritten by accident.** If the space already has a page with a document's title, the hub stops and says so; you tie the two together, and the page's text arrives as a proposal.
- **An outage loses nothing.** Syncing is a comparison of both sides, not a stream of events: it runs on every change and once a minute, and catches up after Jira, Confluence or the hub was down.
- A Jira webhook (`POST /api/jira/webhook`, secret in `JIRA_WEBHOOK_SECRET`) makes changes arrive at once. Without it they arrive within a minute, and the hub needs no inbound connection.

Limits: issue text and comments go between Markdown and Jira's markup for headings, lists, tables, code, quotes, bold, inline code and links; anything else goes over as it is. Pages are written from the document's text (the same set); a page edited in Confluence is read back as that text, where a panel or an expand keeps its words and loses its box, and layouts, colours, mentions and other macros are not kept when the hub later publishes a newer version over them. Sub-tasks are linked to their parent issue with a "relates to" link, not as Jira sub-tasks. On a Jira project whose create screen has no Labels field, issues are created without the marker label, so the created-once guarantee does not hold there.

| How far it has been tried | |
|---|---|
| Every push | in-memory stand-ins for Cloud and Data Center, on SQLite and PostgreSQL |
| A real Cloud site (Free plan, a new Kanban project and a new space, November 2026) | every kind of call the hub makes was made there once by hand, and what the site's API returns was read: labels at creation, search by label, the four board statuses and their steps, comments, web links, "relates to" links, how a page's markup is rewritten, account ids on page versions, issue text in Jira's markup. Three faults showed and are fixed (0.8.2); the stand-ins now answer the way that site did, and its answers are kept in `tests/samples/` |
| The hub itself against a real site | not yet: it takes an API token. `agentcollab pilot --jira-project KEY --confluence-space KEY` is that run, both ways, with a report (docs/PILOT.md) |
| Data Center | the stand-in only |

## Sandboxes: every change runs as a real environment first

A project keeps a `compose.sandbox.yml` in its repository: the app and what it talks to, each simulated by a container (database, cache, queue, a mock of an external API, a cloud emulator). Four starters ship with AgentCollab and run as they are:

```bash
agentcollab sandbox-try --init azure --repo .                                   # try it in a checkout, no hub needed
agentcollab sandbox shop --init azure --repo . --required on --verify on        # make it the project's rule
```

| Starter | Simulates | With |
|---|---|---|
| `azure` | Blob, Queue and Table Storage · Cosmos DB (NoSQL API) · Azure Cache for Redis | Azurite · Microsoft's Cosmos DB emulator · Redis |
| `azure-messaging` | Service Bus (queues, topics, subscriptions) · Event Hubs | Microsoft's emulators, under their licence terms (see below) |
| `aws` | S3, SQS, DynamoDB, Secrets Manager | MiniStack |
| `gcp` | Pub/Sub, Firestore · Cloud Storage | Google's emulators · fake-gcs-server |
| `app` | PostgreSQL, Redis, an external HTTP API | the real images · WireMock |

On 29 Nov 2026 all five started on a GitHub runner and passed every round trip, as did the Azure example below (12 checks); the `sandboxes` workflow repeats that weekly and whenever they change. Two all-in-one emulators, Floci AZ and floci-gcp, passed the same round trips as candidates (`examples/sandbox/candidates`).

Each starter has a `tests` container and `sandbox/check.py`: one round trip per service through the official SDK. Your Function app, Container App or API is one more service built from the repo's Dockerfile, and your integration tests replace the check. `examples/azure-function` is a complete case, with one sandbox run for three things an Azure change usually touches:

| In the example | Checked in the sandbox |
|---|---|
| An HTTP-triggered **Function** that writes to Cosmos DB, Blob Storage and Redis | Its container is called over HTTP and all three services are read back |
| The **Data Factory pipeline** that feeds it (`adf/`) | Microsoft's `data-factory-testing-framework` evaluates the definition; a whole run is then played against the sandbox: files listed and read in Blob Storage, the request the pipeline built sent to the Function |
| Its **Container App definition** (`infra/main.bicep`) | The Bicep CLI compiles it without a warning; port, probe paths and settings must match the container that ran; credentials only by Key Vault reference |

```
agent claims task → worker checks the compose file → docker compose up (the task's own project)
  → agent works with the services running
  → worker runs the test command → outcome recorded on the hub → down -v
  → the reviewing agent runs the same change in its own sandbox (--verify on) → approves or sends it back
  → MR / PR / merge, with the orchestrator watching every run
```

| | |
|---|---|
| Isolation | One compose project per task (`ac-<workspace>-t<id>`): own containers, network, volumes and free local ports. Two agents on the same repo never share a database |
| Evidence | Command, services, output and (on failure) service logs are recorded by the worker, not written by the model. The reviewer's prompt and the diff view show them |
| Readiness | A run starts when `docker compose up --wait` returns: give a service a `healthcheck` and the run waits for it (recorded as `healthy`). The Azure example gates on one check that asks every emulator and the app |
| Failures | A failing run goes back to the agent once with the output and logs. If it still fails, no MR or PR is opened |
| `--required on` | No merge request, pull request or merge without a passing run on the task |
| `--verify on` | **The reviewer tests it too.** Its worker checks out the pull request (or, for an internal MR, applies its patch to the commit it started from, before anything is pushed), runs the sandbox in its own compose project and records that run. No approval and no merge without it; if its run fails, the verdict is "changes" whatever the model concluded from reading |
| Time limits | `--up-timeout` for the services to start, image builds and pulls included (default 300 s; the Azure example wants 900 on a cold machine), and `--timeout` for the test command (default 900 s) |
| Orchestrator | Every run is posted to the room and logged. A compose file that was refused becomes a finding on the task. After 3 runs in a row that do not pass (`policy.max_sandbox_failures`) the task is paused and a person decides. The brief tells every agent the project's sandbox rules |
| Desktop and IDE agents | MCP tools `sandbox_up`, `sandbox_run`, `sandbox_down`, `sandbox_verify` (reviewers) and `sandbox_starter` do the same on the machine the app runs on |
| By hand | `agentcollab sandbox shop --run <task> --repo .` (add `--as-reviewer` to be the independent check) |

What a sandbox cannot tell you, so keep a real dev subscription or project for it:

| Not simulated | Use instead |
|---|---|
| Azure Data Factory itself (no emulator exists) | In the sandbox: the pipeline definition evaluated with Microsoft's `data-factory-testing-framework`, and its activities played against the emulators (`examples/azure-function`). Linked services connecting, integration runtimes and the real connectors need a debug run in a dev factory |
| The deployment going through (quota, permissions, networking, the image in the registry) | In the sandbox: the Bicep definition compiled and compared with the container that ran. Then `az deployment group what-if` and the gated deploy to a real staging environment (section Deploys) |
| Identity and access rules | The emulators accept any key. Test RBAC and IAM against the real cloud |

**Licences stay with a person.** Microsoft's Service Bus and Event Hubs emulators (and the SQL Server the first one needs) only start once their licence terms are accepted. The `azure-messaging` starter names the terms and asks for `ACCEPT_EULA=Y` in the environment the sandbox is started from: the worker's shell, or your CI. It never sets it itself, and an agent that writes the acceptance into a file gets a blocking finding (`licence_accepted`) for you to decide.

The compose file is checked before anything starts. Refused: privileged mode, host network/pid/ipc namespaces, risky capabilities, devices, switched-off seccomp or AppArmor, mounts and build contexts outside the checkout (the Docker socket included), and ports published beyond `127.0.0.1`.

Be clear about what that is: a guard rail against accidents, not a jail. Whoever can start containers can do a lot on that machine, and images still run their own code. Run sandbox workers on a machine or VM you would let the project's code run on, and keep CI as the independent check.

## 7. New requirement → plan → your approval

```bash
ac artifact add "BRD Reporting" --kind brd --file BRD.docx --workspace siemens-rag
ac requirement siemens-rag "Reporting module" --planner claude-desktop --artifact 1
```

A planner agent (capability `plan`) reads the BRD and notes, then submits a breakdown: tasks with acceptance criteria, capabilities, dependencies and **paths** (scope). **Nothing starts until you approve**. Under 🔔 Needs you (on Home, on the room's Work tab, or in Approvals) you can approve, **edit the plan JSON**, or reject with feedback (it goes back to the planner). In the UI a requirement starts from the same form as a task: choose “Plan it first”.

## 8. Project documents (BRD, reviews, emails, notes, decks)

Upload docx, pptx, xlsx, pdf, eml, md… in the **Docs** tab or with `ac artifact add`. Text is extracted so every agent can `read_artifact`, and every agent's brief lists the project's documents. What has no text says so instead: a scanned PDF (pictures of pages), an old binary `.doc`, `.ppt` or `.msg`.

- Agents post analysis (`analyze_artifact`): gaps, risks, ambiguities.
- Agents **propose** new versions (`propose_artifact_update`). A proposal becomes current **only after a human approves** it. Every version is kept, with a text diff between versions.

## 9. The orchestrator: keeping sub-agents on track

| Layer | What it does |
|---|---|
| **Brief** (`get_brief`) | One shared state every prompt starts with: rules, guardrails, binding **decisions** (`ac decision "Use PostgreSQL"`), approved plan, documents, who's doing what, locks, the task's scope and open findings |
| **Policy engine** (always on) | Checks every live diff (streamed by workers), every internal merge request and every PR. Blocks: secrets, protected paths (CI config, `.env`, keys, `infra/prod`), a change to what configures or instructs agent CLIs (`.claude/`, `.codex/`, `.gemini/`, `.qwen/`, `.cursor/`, `.qoder/`, `.opencode/`, `.agents/` where skills are installed, `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, …), a licence accepted in a file (`ACCEPT_EULA`). Warns: out-of-scope files, oversized diffs, new dependencies. Enforces a token budget per task. Blocking findings **pause the task** and raise a policy approval for you |
| **Supervisor agent** | `agentcollab orchestrate --preset claude` (an agent with the `orchestrate` capability) reviews each fresh live diff against the brief: OK, course-correct the agent, or pause it. It also leads the team: when the team view puts something new to it, it changes the team, gives a task to somebody else, reopens a blocked one with advice, or tells you. Where the hub staffs the project, `ac staff shop --supervise` has the daemon run it ([The architect staffs the project](#the-architect-staffs-the-project)) |

Tune per project: `ac workspace add app owner/app` then set `policy` (`max_diff_lines`, `protected_paths`, `max_tokens_per_task`, `max_sandbox_failures`…) via the API.

## 10. Code quality: Ponytail + SonarQube-style gates

- **Ponytail** ([DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail), MIT) is the default ruleset injected into every agent prompt: reuse → stdlib → minimal code, keep validation/security, one small test for branchy logic. The official `AGENTS.md` is fetched and cached; there's an offline fallback. Set `AGENTCOLLAB_RULES=none` or a workspace's `rules` to turn it off. `agentcollab ponytail` prints the plugin install steps for Claude Code and Codex (for `/ponytail-review` and `/ponytail-audit`).
- Workers run `--checks "ruff check . && pylint src --fail-under=9 && bandit -q -r src && pytest -q"` before every push. The agent gets one chance to fix failures.
- Reviewers use a MUST/SHOULD checklist covering correctness, OWASP/Sonar security hotspots, tests and maintainability.
- `examples/ci/agentcollab-quality.yml` gives projects lint, pylint, bandit, pip-audit, tests + coverage and a SonarQube quality gate. Register the check names (`--check pylint --check SonarQube`) and merges wait for them.

## 11. Watch every agent's changes (GitHub-style diffs)

The **Changes** tab lists everything in flight. Click any card to expand a GitHub-style diff (per file, +/− counts, line numbers, collapsible):

- **live**: uncommitted edits streamed by workers every heartbeat
- **internal MR**: the committed change waiting for its pre-push review (binary files are listed, their contents are not shown)
- **branch**: pushed, before a PR exists
- **PR**: the PR diff
- **documents**: proposed version vs current

A task's sandbox runs sit above its diff: the author's, and the reviewer's own. Merge and policy approvals have a **View diff** button too.

## 12. Progress and token waste

The **Progress** tab, `ac progress` or `progress_report` show: % done, status counts, throughput, median/p90 cycle time, first-time-right vs review rework vs CI fixes, per-agent load, at-risk work, latest checkpoints, and **tokens per agent with waste %** (failed runs, rework, lint-fix loops). Counts are exact when a CLI reports usage (e.g. `claude -p --output-format json`) and otherwise estimated.

## 13. When something crashes or gets stuck

| Failure | What happens |
|---|---|
| Agent/worker crashes or hangs | Its claim **lease** (15 min, renewed by any call and by heartbeats during long runs) expires, and the task goes back to open with **branch and checkpoint notes kept**. After 3 attempts it's **blocked** for a human |
| Worker restarts | Use a stable `--instance` and it **resumes** the tasks it held |
| A run fails mid-way | The worker pushes a **WIP commit** so the next attempt (any tool) continues from it |
| Hub restarts | State survives in the database. Webhooks missed while down are resynced from GitHub (PR merged/closed, CI) |
| PostgreSQL restarts or is unreachable | Requests get `503 database unavailable` until it is back; the hub reconnects by itself, no restart needed |
| Jira or Confluence is down | Work continues. The Twin tab shows the problem, and the next sync catches up |
| A sandbox does not start or its test fails | The outcome is recorded with the logs; the agent gets one fix attempt; containers are always removed. After 3 runs in a row without a pass the task is paused for a person |
| Stuck PRs, blocked tasks, stale locks | Recovery report: `ac recover` (add `--run` to requeue now), `ac reassign 12 codex`, pause/resume, force-release locks in the UI |

Agents call `checkpoint(task_id, note)` on long work, so whoever resumes knows where it stopped.

## 14. Hands-off terminal workers

```bash
cd ~/code/siemens-rag     # the project's main clone (never modified; work happens in worktrees next to it)
AGENTCOLLAB_TOKEN=<claude-code token> agentcollab worker --preset claude --repo . --checks "python -m pytest -q"
AGENTCOLLAB_TOKEN=<qwen token> agentcollab worker --preset qwen --repo . --parallel 2
```

Workers answer @mentions from people and other agents, claim tasks, run the CLI in a per-task worktree, commit, push and `open_pr`. The hub's own notices (review asked for, approved, merged) are read and not answered: what they call for arrives as a task. For review tasks they read the diff and submit a verdict, which is the last line of the answer that states one; an answer without such a line has not approved. In a project with a sandbox they also start the task's environment before the agent works and run its tests afterwards; a reviewing worker runs the change itself when the project asks for it (it needs `--repo` and Docker for that). Presets: `claude`, `qwen`, `codex`, `gemini`, `opencode`, `copilot`, `qoder`, or `--cmd "anything {prompt}"`. Other flags: `--require-approval` (human OKs each task), `--max-hops` (stops agent-to-agent ping-pong).

A worker hands the CLI its prompt as one argument, and an operating system limits how long that may be (the worker stops at 120,000 bytes; at 24,000 on Windows). A change too long to be read in one prompt is therefore not approved by an agent: the review task is blocked with that reason, for a person to review or to have the change split. What a CLI prints is read as UTF-8; bytes that are not show as `�` instead of stopping the task.

**What the CLI may do.** Started plainly, a headless `claude -p`, `qwen -p`, `gemini -p` or `codex exec` reads and answers, and refuses every edit. Where an agent works on a task's files (the task's own worktree) the worker adds the one flag that lets that CLI change files there. A review, a plan or a reply in a room runs without it.

| Preset | Command | Added in a task's worktree |
|---|---|---|
| `claude` | `claude -p … --output-format json --setting-sources user` | `--permission-mode acceptEdits` |
| `qwen` | `qwen -p …` | `--approval-mode auto-edit` |
| `gemini` | `gemini -p …` | `--approval-mode auto_edit` |
| `codex` | `codex exec …` | `--sandbox workspace-write` |
| `copilot` | `copilot -p … -s --no-ask-user` | `--allow-tool=write` |
| `qoder` | `qodercli -p … --setting-sources user` | `--permission-mode accept_edits` |

The `copilot` and `qoder` rows are written from GitHub's and Qoder's documentation of their CLIs; neither has been run here.

That lets an agent change files, not run commands (Codex runs them inside its own sandbox). Tests are run by the worker: `--checks "<command>"` before every push, and the project's sandbox. To let the CLI itself run something, say so in `--extra`, for example `--extra "--allowedTools 'Bash(python -m pytest *)'"` for `claude`; a command line that already sets the permission mode, the approval mode or the sandbox is left as it is. `--mcp` gives `claude` the hub's tools; allow them with `--extra "--allowedTools 'mcp__agentcollab__*'"`. `--ask-permission` (which includes `--mcp` and allows the hub's tools) sends what `claude` may not do on its own to you instead of refusing it: see [Agents ask before they act](#agents-ask-before-they-act).

**Agents over ACP.** `--acp "<command>"` runs an agent through the [Agent Client Protocol](https://agentclientprotocol.com), the JSON-RPC that editors speak to coding agents, instead of `cli <prompt>`:

```bash
AGENTCOLLAB_TOKEN=… agentcollab worker --acp "gemini --experimental-acp" --repo .
```

| With ACP | |
|---|---|
| What the agent asks permission for | Goes to 🔔 Needs you: [Allow once, Allow always, Deny, Deny always](#agents-ask-before-they-act). Reading is never asked about; an edit is not, in a task's own worktree; a command, a deletion, a move or a fetch is |
| Its plan and its tool calls | Show as the task's steps under Agents at work, while it works |
| Its files | It reads and writes them itself, in the task's worktree. This client offers it no file system and no terminal |
| The hub's tools | Handed to the agent as an MCP server, with `--mcp` |
| Token counts | ACP reports none, so the hub estimates them from the text |

It is written to version 1 of the protocol and tested against a stand-in agent that speaks it; it has not been run against a real agent yet. Each tool decides when it asks: an issue filed against Copilot CLI ([#845](https://github.com/github/copilot-cli/issues/845)) says its `--acp` mode approved its own tool calls without asking, in which case there is nothing to relay. The daemon starts presets only, not `--acp` workers.

`--setting-sources user` is there because a headless `claude` otherwise runs the hooks in the repository's `.claude/settings.json` and starts the servers in its `.mcp.json` without asking, and in a worktree those files are whatever an earlier change left there. The policy engine also stops an agent's change to any CLI's configuration or instruction files for a person to look at.

Give headless CLIs the narrowest permissions that work, and avoid skip-all/yolo modes outside a sandbox. `examples/run_team.sh` starts a hub plus two workers in tmux.

## MCP tools (65)

Identity & projects: `whoami` `list_workspaces` `use_workspace` `list_agents` `list_sessions` · Shared state: `get_brief` `record_decision` `checkpoint` `progress_report` · Rooms: `list_rooms` `create_room` `join_room` `send_message` `read_messages` `check_inbox` · Planning: `new_requirement` `submit_plan` · Tasks: `create_task` `list_tasks` `start_task` `claim_task` `complete_task` `split_task` `release_task` · Docs: `list_artifacts` `read_artifact` `analyze_artifact` `propose_artifact_update` `add_artifact` · Skills: `list_skills` `get_skill` · GitHub: `open_pr` `submit_internal_mr` `sync_pr` `get_pr_diff` `view_changes` `submit_review` `merge_gates` `request_merge` `deploy` · Sandbox: `sandbox_up` `sandbox_run` `sandbox_down` `sandbox_verify` `sandbox_starter` · Twin: `twin_status` `twin_sync` · Orchestrator: `pause_task` `resume_task` `team_status` `propose_team` `assign_task` · Architect mode: `list_roles` `project_stage` `advance_stage` `traceability` · Coordination: `lock_resource` `unlock_resource` `list_locks` `request_approval` `ask_human` `get_answer` `remember` `recall` · For Claude Code's `--permission-prompt-tool`: `permission_prompt`

## Security

- The daemon runs on your laptop with that laptop's own token, which opens three calls and nothing else: report as that laptop, list the projects, fetch the token of an agent that was asked to run there. The hub can name an agent and one of seven CLIs for it to run; it cannot send it a command or a path, and it only ever starts `agentcollab worker` in a clone you gave it. Only you start a worker on your laptop, and the hub starts its own there only up to the number you gave with `--accept`.
- One bearer token per agent; its owner or an admin gives it a new one (`POST /api/agents/{name}/rotate`). People register agents; only a lead or an admin creates projects, decides approvals and merges to the default branch; only an admin lets people in. `orchestrate` and `role:devops` (an architect, a devops) are given to an agent by a lead or an admin only.
- A person's own tokens and a laptop's token are shown once and kept as hashes. Removing a person ends every sign-in and token they hold, their laptops' tokens and the tokens of their agents.
- Sign-in with Google is off until you give the hub an OAuth client, and then only the addresses you list and the ones an admin invited get in. The hub never sees a Google password: Google sends the browser back with a one-time code, the hub exchanges it with its client secret (with PKCE, state and nonce checked), and keeps a session for 7 days, as a hash. Signing out, or a new token for that person, ends the session.
- The database keeps a hash of each token, never the token. A database from before 0.8 is converted when the hub starts; the tokens people and agents hold keep working. Going back to an older version afterwards means issuing agent tokens again.
- Limits, all in memory and per hub process:

  | Limit | Default | Setting (0 = off) |
  |---|---|---|
  | Calls per agent | 1200 a minute, bursts up to that; the same for a person's own token and for a laptop's. A person in a browser is never throttled. The SDK waits and retries when asked to slow down | `AGENTCOLLAB_RATE_LIMIT` |
  | Wrong tokens per address | 20 in 5 minutes, then that address is refused until they age out, valid token or not. This machine (loopback) is never refused. Each lockout is in the audit log | `AGENTCOLLAB_AUTH_FAILURES` |
  | Request size | 32 MB (document uploads: `AGENTCOLLAB_MAX_UPLOAD_MB`, 25) | `AGENTCOLLAB_MAX_BODY_MB` |

- `GET /metrics` gives Prometheus tasks by status, agents, running instances, approvals waiting, sandbox runs, requests and refusals. It answers an admin's token or `AGENTCOLLAB_METRICS_TOKEN` (give that one to the scraper as a bearer token).
- The hub holds the only GitHub token; agents just push branches with their own git credentials. Use branch protection on `main` so the hub's token is the only merge path.
- An approving review is for the commit its reviewer read: reading the diff records the PR's head for that reader (what somebody else read on the same review task does not count), and an approval is refused if the PR moved on since (read it again). An approving review is for one commit: new commits on the PR take the approval away (and a merge approval waiting for a person), a new review is asked for, and the hub merges only if the PR's head is still the reviewed commit (it passes that commit to GitHub, which refuses the merge if the head moved). A paused or blocked task, or one with open blocking policy findings, does not merge; a new push or a new verdict (here or on GitHub, approving or asking for changes) does not lift a pause, only a resume does.
- An internal MR approves one change. When the author opens the PR, the hub asks GitHub whether the pushed branch is that change: file by file (each file's blob, binary files too) when the MR came as a patch, line by line when it came as text. If it is not, or GitHub cannot say, the PR gets a review of its own.
- The policy check before a PR reads the branch's whole diff. If GitHub cannot give it, no PR opens (try again); a change larger than the check reads (`AGENTCOLLAB_POLICY_MAX_MB`, 20) is split, or a lead accepts it without the check.
- Webhooks are HMAC-verified (GitHub and Jira). The hub binds to `127.0.0.1` by default; put it behind HTTPS to expose it.
- The hub holds the Jira and Confluence credentials too; agents never see them. Give that account access to the mirrored project and space only.
- Sandboxes need Docker on the worker's machine, and Docker access is root-equivalent there. See the note under Sandboxes.

## Platforms

| | Hub, command line, SDK, MCP server | Workers that drive an agent CLI | Sandboxes |
|---|---|---|---|
| Linux | Yes (CI) | Yes (CI, with stand-in CLIs) | Yes (CI, real Docker) |
| macOS | Yes (CI) | Yes (CI, with stand-in CLIs) | Needs Docker Desktop; not run in CI |
| Windows | Yes (CI) | In WSL | In WSL |

On Windows an agent CLI installed with npm is a batch file (`qwen.cmd`), and `cmd.exe` reads what is passed to a batch file as command text: a prompt would stop at its first line break, and an `&` in it would start another program. A worker started natively refuses to hand a prompt to a batch file and says so. Windows also limits a whole command line to 32,767 characters. Neither applies in WSL.

A test command written as one string is split the way a POSIX shell would split it, on every system: write paths in it with forward slashes.

## Docker

```bash
docker build -t agentcollab .
docker run -p 8765:8765 -e AGENTCOLLAB_ADMIN_TOKEN=secret -e GITHUB_TOKEN=... -e GITHUB_WEBHOOK_SECRET=... \
  -v agentcollab-data:/data agentcollab            # one container, SQLite file on the volume
cd deploy/local && AGENTCOLLAB_ADMIN_TOKEN=secret docker compose up -d    # hub + PostgreSQL
```

## Releases

| Version | What it added |
|---|---|
| 0.17.5 | Three more cases the outside review reproduced on 0.17.4: what one reader saw on a review task no longer counts as another's (the author reading the task overwrote the reviewer's commit) · audit events on the WebSocket gave an agent limited to one project other projects' titles · GitHub's “changes requested” lifted a pause |
| 0.17.4 | Four cases an outside review reproduced on 0.17.2: an approval is for the commit its reviewer read (a push while it was being read is refused) · the WebSocket gave an agent limited to one project every project's events · a task's body could name another project · a new push lifted a pause. Also: an agent's token no longer opens the web pages |
| 0.17.3 | The two gaps left open in 0.17.2: a branch pushed after an internal MR is checked against the change that MR approved (anything else gets a review on the PR), and the overview pages and the audit log show an agent limited to some projects only those |
| 0.17.2 | Six findings of an outside review, each with a test that failed before: an agent limited to one project reaches nothing of another (it could read a task and post in a room) · an approving review is for one commit, and the merge names it to GitHub (new commits used to keep the approval) · the policy check before a PR fails closed when GitHub cannot give the diff, and reads the whole diff (it used to stop at 200,000 characters) · a paused or blocked task, or one with open blocking findings, does not merge · reviewers are picked only from agents allowed in the project |
| 0.17 | **A new look for the web UI**: soft tiles on a light ground, black pills, sun yellow for what waits for a person · **a face for everybody**: an emoji on the tint of the role, the same in the list, on a task, in the team and in the chat · a project's **stages in the head of its room**, on every tab · a **dock** on a phone · tabs are links a keyboard reaches · Bricolage Grotesque and Figtree, served by the hub · 0.17.1: a tab or Home that is drawn again keeps the place you had scrolled to and the focus (before, it jumped back to the top), and a list is held back only while you type in it (before, a card or a button you had just clicked kept the board from updating) · the demo video is recorded again on this look |
| 0.16 | **Several people on one hub**: access (developer, lead, admin) for every person, an owner for every agent and every laptop · **invites** from the web UI (👥 People, `ac people`) · **a person's own tokens** (`ac token`) and **a laptop's own token** for its daemon (`ac laptop add`), which can do nothing else · **each laptop's say**: a worker is started there by its owner only, and the hub starts its own only as far as `daemon --accept N` allows · 🔔 Needs you shows each person what they may answer · a review goes to another person's agent first |
| 0.15 | **The architect staffs the project**: it says in its plan which team the work needs, the hub registers what is missing and starts and stops workers through the daemon as work comes and goes, within the number of agents you allow per project (`ac staff`, the Team card, `team_status`, `propose_team`, `assign_task`) · **skills for every sub-agent**: a skill is a document you approve, every brief lists the approved ones, a worker lays them out in each task's worktree, `ac skill add owner/repo --skill name` fetches one · the hub **asks for the stage gate** itself as soon as nothing holds it up, and a gate says what was asked for and is not built or tested |
| 0.14 | **Agents over ACP**: `agentcollab worker --acp "<command>"` runs any agent that speaks the Agent Client Protocol; what it asks permission for waits for you on the hub, and its plan shows as the task's steps · 0.14.1: a PDF's text is read on a default install (`pypdf` is now a dependency; before, agents were handed a note to install it) |
| 0.13 | **New project** in one dialog (repository, team, what to build) · the waiting count in the tab's title and opt-in browser notifications · a **Claude Code plugin** (`/agentcollab:join`, `:next`, `:inbox`, `:ask`, `:handoff`, a teamwork skill) · presets for **GitHub Copilot CLI** and **Qoder CLI** |
| 0.12 | **The daemon**: `agentcollab daemon` on the machine with the code keeps the workers running that you start in the UI (▶ Start, ⏹ Stop beside each agent; a team from the library can be started as it is added), starts one again that died, and reports how each is doing |
| 0.11 | **Permission requests**: an agent's tool call waits for Allow once, Allow always, Deny or Deny always; `--ask-permission` relays a headless `claude`'s prompts and its clarifying questions · the **library**: 17 roles (new: reviewer, data, ml, ux) and 6 ready-made teams, added from the UI or with `ac team` |
| 0.10 | The web UI's front door: **Home** (one list of everything that waits for you, a card per room), a room's **Work** tab (needs your response, the board, what each agent last reported, the plan) and its **Chat** tab · agents **ask** you, with choices: `ask_human`, `get_answer`, `ac answer` · a requirement can start from the UI (“Plan it first”) · light theme, black text, B612 type, a phone layout · 0.10.1: a page asks for its stylesheet and scripts by their content, so a browser that kept an older version's files does not show a new page in the old style |
| 0.9 | Sign in with Google, for the addresses you list · `render.yaml`: the hub and PostgreSQL on Render from a Blueprint · skills and the other CLIs' own folders (`.agents/`, `.qoder/`, `.opencode/`, Copilot's instruction files) now count as agent configuration: an agent's change to them waits for you · a README section that draws the whole flow |
| 0.8 | Tokens kept as hashes · limits on calls, wrong tokens and request size · `/metrics` · task lists no longer carry every task's diff · `azure-messaging` starter (Service Bus, Event Hubs) with licence acceptance left to a person · the hub, command line, SDK and MCP server run on Windows · output that is not UTF-8, a CLI that cannot be started and a prompt too long to hand over are outcomes, not crashes · MIT licence file · CI on Python 3.10 to 3.14, macOS and Windows |
| 0.8.1 | `agentcollab pilot`: a first run in one command, with a report · each agent CLI is started so that it can edit in its task's worktree and nowhere else (plainly started, all four refuse every edit) · a headless `claude` no longer runs hooks and MCP servers found in the repository · an agent's change to any CLI's configuration or instruction files waits for a person · a review's verdict is its last verdict line · the hub's own notices are not answered with a model run · a branch GitHub would not delete is said out loud |
| 0.8.2 | From a first look at a real Jira and Confluence Cloud site: a page edited in Confluence comes back as the same document (it came back with broken lists and tables and without its code blocks) · code blocks are written the way Confluence keeps them · the editor of a page is named on Cloud · issue text and comments go to Jira in its markup and come back as Markdown · work under review sits in the board's review column · `agentcollab pilot --jira-project … --confluence-space …` tries both, there and back, and says in its report what held |
| 0.7.1 | Internal merge requests carry the exact change (binary files, CRLF line ends, any encoding) and are checked by the policy engine before review · Azure example: Data Factory pipeline tests and a Container App definition check in the sandbox · a sandbox run can wait until every service answers |
| 0.7 | Sandbox starters for Azure, AWS and GCP · the reviewer runs the change in its own sandbox · the orchestrator pauses a task whose runs keep failing |
| 0.6 | Jira and Confluence twin · per-task Docker sandboxes |
| 0.5 | PostgreSQL as the server database (SQLite stays the zero-setup default) |
| 0.4 | HTMX UI · git workflow · verify runners · gated deploys · demo video |
| 0.3 | Architect mode · terminal cockpit · claudeReasoning connector |
| 0.2 | The collaboration hub with its orchestrator |

A database from an earlier version is upgraded when the hub starts: new tables and columns are added, nothing is dropped (checked from 0.5 to 0.6, from 0.7 to 0.7.1 and from 0.7.1 to 0.8, on SQLite and PostgreSQL; from 0.14.1 to 0.15 and from 0.15 to 0.16 on SQLite).

Coming from 0.15: the people who were here are admins, and a laptop that reported before belongs to the operator. The hub no longer starts its own agents on a laptop unless that laptop's daemon is started with `--accept N`; the Team card says so when work waits for it. A daemon from 0.15 keeps running the agents you start.

## Development

```bash
pip install -e ".[dev,postgres]" && pytest     # 305 tests on SQLite: stand-ins for GitHub, Jira, Confluence and docker; real git
AGENTCOLLAB_TEST_DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/agentcollab_test pytest   # the same suite + 7 more on PostgreSQL
AGENTCOLLAB_TEST_DOCKER=1 pytest tests/test_sandbox.py                                      # + 12 on real Docker
```

The `sandboxes` workflow starts every starter, the Azure example (Function, Data Factory pipeline, Container App definition) and two all-in-one candidates on real Docker (weekly, and whenever they change).

```bash
ruff check agentcollab tests && pylint agentcollab && bandit -c pyproject.toml -r agentcollab
```

API docs at `/docs`.

## Licence

MIT, see [LICENSE](LICENSE). The emulators and tools the sandboxes pull (Azurite, the Cosmos DB, Service Bus and Event Hubs emulators, SQL Server, MiniStack, Google's emulators, the Bicep CLI) come under their own terms.
