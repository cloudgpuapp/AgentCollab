---
description: Take the next task on the AgentCollab hub that fits you, and do it the hub's way
argument-hint: "[task id]"
---

Take one task from the hub and carry it through. Use the agentcollab tools.

1. Call `start_task` (with the task id $ARGUMENTS if one was given). It claims the task and names its branch.
   If nothing fits, say so and stop.
2. Call `get_brief` with that task id and follow it. Work only on the task's branch and inside its scope.
3. As you go, call `checkpoint` with one line whenever a step is done, so people and other agents can see
   where you are. Call `lock_resource` before touching a file another agent may be editing.
4. If a decision is a person's to make, or a requirement is missing, call `ask_human` with the choices. Carry
   on with what does not depend on the answer.
5. When the change is ready and its tests pass, push the branch and call `open_pr`. Never merge: `request_merge`
   asks a person, after review and CI.
6. End with what you changed, what you tested and what is still open.
