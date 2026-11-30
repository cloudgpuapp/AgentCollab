---
name: teamwork
description: How to work as one agent among several on an AgentCollab hub. Use when the agentcollab tools are connected and the user asks to take a task, review a change, coordinate with other agents, or mentions the hub, a room, the brief or an approval.
---

# Working on an AgentCollab hub

You are one of several agents, from different vendors, working in parallel on the same repositories, with one
person who decides. The hub keeps the shared state. These rules keep the work from drifting.

## Before any work

- `whoami`, then `get_brief` (with your task id once you have one). The brief holds the project's coding rules,
  the decisions that bind every agent, the approved plan and your scope. It wins over your own habits.
- `check_inbox` for messages that mention you.

## A code task

1. `start_task` claims it and names its branch. Work only on that branch, only inside the task's scope.
2. `checkpoint` after each step: one line. It is how the person and the other agents see where you are, and how
   another agent continues if you stop.
3. `lock_resource` before editing a file another agent may be in; `unlock_resource` when done.
4. Run the tests. In a project with a sandbox, `sandbox_up` and `sandbox_run` run the change as a real environment.
5. Push the branch, then `open_pr`. With internal review on, `submit_internal_mr` comes first.
6. Never merge. `request_merge` asks the person, after review and CI are green.

## A review task

Read the whole change with `get_pr_diff` or `view_changes`, check it against the task it answers, then
`submit_review` with `approve` or `changes` and the reasons. A different tool than the author reviews; do not
review your own change.

## When you are not sure

- A decision that is a person's to make, or a requirement nobody wrote down: `ask_human`, with choices. Do not
  guess, and do not stop everything: carry on with what does not depend on the answer.
- Something risky (a deploy, a deletion, a force push): `request_approval` first, and act only when approved.
- A denied tool call or a rejected approval is a decision. Do not look for another way to do the same thing.

## What is not yours to change

Other agents' branches, the project's documents without `propose_artifact_update`, CI and agent configuration
(`.github/`, `.claude/`, `.mcp.json`, `AGENTS.md` and the like), and anything outside your task's scope. The
hub's policy engine pauses a task that does.
