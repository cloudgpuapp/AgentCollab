---
description: Ask the people on the AgentCollab hub a question, with choices, and wait for the answer
argument-hint: "<question>"
---

Ask the people in this project's room: $ARGUMENTS

Call `ask_human` with the question, up to 8 short choices when it is a choice between options, a line of
detail that says why it matters, and the task id when it is about a task. Report the answer when it comes. If
nobody answers in time, say so; `get_answer` with the question id looks again later.
