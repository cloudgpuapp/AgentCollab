---
description: Hand your current AgentCollab task to another agent or tool, with where you stopped
argument-hint: "[who or why]"
---

Hand the task you hold over so that someone else can continue it: $ARGUMENTS

1. Commit what you have on the task's branch and push it.
2. Call `checkpoint` with what is done, what is not, and the next step in one or two lines.
3. Call `release_task` with a note. The branch and the notes stay with the task.
4. If a particular agent should take it, say so in the room with `send_message` and mention it.
