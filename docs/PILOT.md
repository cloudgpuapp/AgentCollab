# A first real run: two agents, one small change

Every test in this repository uses stand-ins for the agent CLIs. This is the checklist for the first run with real
ones. Expect it to find things: the point is to learn what, on a repository where nothing can go wrong.

## What you need

| | |
|---|---|
| A throwaway GitHub repository you own | With a README and one commit on `main`. Private is fine |
| A GitHub token for the hub | Fine-grained, that repository only: contents read/write, pull requests read/write, checks read |
| Two agent CLIs, installed and signed in | For example `claude` and `qwen`, or `claude` and `codex`. Two vendors, so one can review the other |
| Git on this machine able to push to the repository | The workers push branches with your git credentials, not with the hub's token |
| Python 3.10+ | Docker only for the sandbox step at the end |
| Linux, macOS or WSL for the two workers | The hub runs on Windows too; the workers do not drive an agent CLI there (README: Platforms) |

## Steps

```bash
# 1. the hub (terminal 1)
pip install -e .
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
```

## What should happen

| # | You should see | Where |
|---|---|---|
| 1 | The coder claims the task; a branch `agent/coder/t1-…` and a worktree next to the clone appear | `ac watch`, `git worktree list` |
| 2 | Its uncommitted changes show up while it works | Changes tab, or `ac diff 1` |
| 3 | A pull request opens on GitHub | The task card, and GitHub |
| 4 | A review task goes to the reviewer; it reads the diff and answers approve or changes | `ac watch` |
| 5 | On "changes": a fix task for the coder on the same branch, then a second review | Tasks tab |
| 6 | A merge approval waits for you | `ac approvals`, then `ac approve <id>` |
| 7 | The pull request is merged and the branch deleted | GitHub |

## Where it is most likely to stop, and what to try

| Symptom | Likely cause | Try |
|---|---|---|
| The worker says the CLI exited with an error at once | The preset's command line does not fit your CLI's version. The presets are `claude -p … --output-format json`, `qwen -p …`, `codex exec …`, `gemini -p …` (`agentcollab/worker.py`) | `--cmd "your-cli its-flags {prompt}"` instead of `--preset`, and tell me what worked |
| The CLI waits for a permission and nothing moves | Headless CLIs need their tools allowed up front | `--extra "--allowedTools 'Read,Edit,Write,Bash(pytest:*)'"` for `claude`; the equivalent flag of the other CLI |
| `git push failed` in the task result | The worker's shell cannot push to the repository | `git push` by hand from that clone once |
| The pull request opens but the task never moves on | The hub cannot hear GitHub (no webhook on a local hub) | Wait: the hub also asks GitHub every 5 minutes. Or `ac recover --run` |
| The reviewer never picks up the review | It has no `review` capability, or it is the author | `ac register` the reviewer with `--cap review`; two different agents |
| Something else | | `ac recover`, the worker's terminal output, the task's result in the UI |

## Then, one at a time

1. **Internal review before anything is pushed:** `ac settings pilot --pre-push-review on`, a second task.
2. **A sandbox:** `agentcollab sandbox-try --init app --repo .` (needs Docker) and commit what it wrote. Then
   `ac sandbox pilot --init app --repo . --required on --verify on` and a third task: the reviewer now runs the
   change itself.
3. **A desktop app as a third agent:** `agentcollab connect claude-desktop` prints the setup.
4. **Architect mode on a real requirement:** the README section "Architect mode".

When something breaks, the most useful things to send back are the worker's terminal output from the failing
step, the CLI's version (`claude --version`, `qwen --version`, …) and the task's result text.
