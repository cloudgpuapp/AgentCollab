# A first real run: two agents, one small change

Every test in this repository uses stand-ins for the agent CLIs. This is how to make the first run with real
ones, on a repository where nothing can go wrong. Expect it to find things: that is the point.

| What | Has it run for real? |
|---|---|
| The hub, two workers, git and GitHub (pull request, diff, review comment, merge) | Yes, with the stand-in agent, against github.com (0.8.1) |
| An agent CLI (`claude`, `codex`, `qwen`, `gemini`) driven by a worker | Not yet. The command lines below are taken from each CLI's documentation, not from a run |
| Jira and Confluence | Each kind of call the hub makes: yes, once by hand on a real Cloud site (0.8.2), which showed three faults that are fixed. The hub itself against a real site: not yet, see the option below |

## One command

```bash
pip install -U "git+https://github.com/mahi80/AgentCollab"
gh auth login && gh auth setup-git             # once, if gh and git are not signed in on this machine
agentcollab pilot --new-repo agentcollab-pilot # a private repository of yours, made for this
```

| It does | With |
|---|---|
| Starts a hub on this machine, with a database of its own | `agentcollab serve` |
| Registers a coder and a reviewer, and starts a worker for each | `agentcollab worker`, on the agent CLIs it finds: `claude`, `codex`, `qwen`, `gemini` |
| Creates one task: `hello.py` with `greet(name)`, and a test | |
| Follows it: branch, pull request, review, merge approval, merge | It asks you before the merge |
| Stops what it started and writes `pilot-report.md` | In `./agentcollab-pilot-<time>/`, next to the clone, the database and the logs |

The report holds the versions, what was expected and what happened, the timeline, the task's result, the room and
the last lines of each log. It holds no token. When something did not work, it is the thing to send back.

| Option | For |
|---|---|
| `--repo OWNER/NAME --yes` | A repository that exists (it gets one pull request with two small files) |
| `--coder`, `--reviewer` | `claude`, `codex`, `qwen`, `gemini`, a command line with `{prompt}`, or `demo` |
| `--approve` | Approve the merge without being asked at the terminal |
| `--checks "python -m pytest -q"` | A command the coder's worker runs before it pushes |
| `--pre-push-review` | Have the change reviewed before anything is pushed |
| `--jira-project KEY --confluence-space KEY` | Jira and Confluence too, there and back (`JIRA_URL`, `JIRA_EMAIL`, `JIRA_TOKEN` in the environment, see below) |

`--coder demo --reviewer demo` runs a stand-in instead of an agent: it writes the two files and approves, with no
model. It shows that the hub, git and GitHub work together on your machine, and nothing about an agent. If the
stand-in passes and a real CLI does not, the difference is in how that CLI was started.

The hub's GitHub token is `GITHUB_TOKEN` if set, else the `gh` CLI's sign-in. A fine-grained token for the pilot's
repository needs contents and pull requests, read and write; `--new-repo` also needs the right to create one.
The workers push with this machine's git credentials, not with that token.

## With Jira and Confluence

```bash
export JIRA_URL=https://your-site.atlassian.net JIRA_EMAIL=you@example.com
read -rs JIRA_TOKEN && export JIRA_TOKEN       # an API token: id.atlassian.com → Security → API tokens
agentcollab pilot --repo you/agentcollab-pilot --yes --jira-project KAN --confluence-space ACT
```

Use a test project and a test space. The token stays in that terminal: the hub the pilot starts reads it from
there, and neither the agents nor the report get it. Issues already waiting in the project with the `agent-ready`
label are left alone: the pilot starts its own task and no other.

| The pilot | And then checks |
|---|---|
| Lets the hub mirror the task into the Jira project | The issue is there, its text is in Jira's markup, and it is Done once the pull request is merged |
| Publishes a small document (a nested list, a table, a code block) to the space | The page is there and holds that text |
| Writes a comment on the issue, as a person would, with the account the token belongs to | The comment reached the project's room, as Markdown |
| Changes a few words on the page, the same way | The change came back as a proposed version of the document, and it is the same document with only that change in it |

The report lists each check with yes or NO, and for the last one the difference, line by line. A NO there is a
fault in the hub's reading or writing of your site's markup: send the report back.

## What each agent CLI is started with

| CLI | Command | Added where the agent works on the task's files |
|---|---|---|
| `claude` | `claude -p … --output-format json --setting-sources user` | `--permission-mode acceptEdits` |
| `qwen` | `qwen -p …` | `--approval-mode auto-edit` |
| `gemini` | `gemini -p …` | `--approval-mode auto_edit` |
| `codex` | `codex exec …` | `--sandbox workspace-write` |

Started plainly, a headless run of any of these reads and answers, and refuses every edit. With the flag in the
third column the agent can change files in its worktree. It cannot run commands (Codex can, inside its own
sandbox): the tests are the worker's to run, with `--checks`. A reviewer gets nothing from the third column.

## Where it is most likely to stop

| The report says | Likely cause | Try |
|---|---|---|
| `ended blocked: … (no changes were made)` | The CLI answered and changed nothing: it was not allowed to write, or it did not understand the task | Read the answer in the report. Start the CLI by hand in a scratch folder with the command above |
| `exit 2` or `unknown option` in the task's result | The CLI's version does not know one of the flags above | `--coder "your-cli its-flags {prompt}"`, and send the report |
| `exit 126 … is a batch file` | A worker started natively on Windows | Run the pilot in WSL (guide: Platforms) |
| `git could not clone` or `cannot push` before anything starts | git on this machine is not signed in to GitHub | `gh auth setup-git` |
| `GitHub did not give the repository` | The token cannot create or see it | `--repo` with a repository made by hand, or another token |
| `ended failed: … the hub could not open the pull request: GitHub 403 …` | The hub's token may not open pull requests there. The branch is pushed | A token with pull requests read and write on that repository |
| The review says `changes requested` again and again | The reviewer's answer has no `VERDICT: APPROVE` line, or it does not approve | Read its comments in the room section of the report |
| `not finished after 1800 seconds` | An agent run is slow or waiting | The worker logs in the report; `--timeout`, `--agent-timeout` |

## The same by hand

```bash
# 1. the hub (terminal 1)
export AGENTCOLLAB_ADMIN_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(24))")
export AGENTCOLLAB_HUMAN=mahi GITHUB_TOKEN=github_pat_...
echo "$AGENTCOLLAB_ADMIN_TOKEN"            # you sign in to http://127.0.0.1:8765 with it
agentcollab serve

# 2. the project and two agents (terminal 2, same AGENTCOLLAB_ADMIN_TOKEN)
export AGENTCOLLAB_URL=http://127.0.0.1:8765
alias ac='agentcollab --token $AGENTCOLLAB_ADMIN_TOKEN'
ac workspace add pilot <you>/<repository> --no-ci      # the pilot repository has no CI to wait for
ac register coder    --runtime qwen-code   --cap code       # prints the agent's token, once
ac register reviewer --runtime claude-code --cap review

# 3. one worker per agent, each in its own terminal, inside a clone of the repository
cd ~/code/<repository>
AGENTCOLLAB_TOKEN=<coder token>    agentcollab worker --preset qwen   --repo .
AGENTCOLLAB_TOKEN=<reviewer token> agentcollab worker --preset claude --repo .

# 4. one small task, then watch (terminal 2)
ac task pilot "Add hello.py with a function greet(name) and a pytest test for it" --requires code
ac watch                                   # or the web UI
ac approvals                               # when the review is in: ac approve <id>
```

## Then, one at a time

1. **Internal review before anything is pushed:** `agentcollab pilot … --pre-push-review`.
2. **A sandbox:** `agentcollab sandbox-try --init app --repo .` (needs Docker) and commit what it wrote. Then
   `ac sandbox pilot --init app --repo . --required on --verify on` and another task: the reviewer now runs the
   change itself.
3. **A desktop app as a third agent:** `agentcollab connect claude-desktop` prints the setup.
4. **Jira and Confluence:** the section "With Jira and Confluence" above, on a test project and a test space.
5. **Architect mode on a real requirement:** the guide section "Architect mode" (docs/GUIDE.md).
