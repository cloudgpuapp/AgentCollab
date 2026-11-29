import asyncio
import json
import os
import sys
import threading

import pytest

from agentcollab.mcp_server import build
from agentcollab.worker import PRESETS, Worker, edit_flags, verdict_of

from .test_sandbox import git_project


def make_worker(client, **kw):
    return Worker(client=client, command=list(PRESETS["echo"]), rooms=["general"], poll_wait=0,
                  log=lambda *_: None, **kw)


def test_worker_answers_mentions_and_tasks(admin, agent):
    qwen = agent("qwen", "qwen-code")
    admin.say("general", "@qwen old mention before the worker started")
    w = make_worker(qwen)
    assert w.step(wait=0) is False  # old mentions are not replayed

    admin.say("general", "@qwen summarise the plan")
    assert w.step(wait=0) is True
    last = admin.messages("general")[-1]
    assert last["sender"] == "qwen" and last["text"].startswith("@mahi echo:")
    assert "summarise the plan" in last["text"]

    t = admin.create_task("general", "Add unit tests", assignee="qwen")
    w.step(wait=0)
    done = qwen.tasks(status="done")
    assert done and done[0]["id"] == t["id"] and "echo:" in done[0]["result"]

    # cursor survives a restart
    w2 = make_worker(qwen)
    assert w2.cursor == w.cursor


def test_the_hubs_own_notices_are_read_not_answered(admin, agent, tmp_path):
    """"Task for @qwen", "approved @qwen", "merged @qwen": each mentions the agent, and none asks it anything.
    Answering one is a model run that nobody wanted."""
    runs = tmp_path / "runs.txt"
    counting = [sys.executable, "-c", "import sys; open(sys.argv[2], 'a').write('run\\n'); print('ok')",
                "{prompt}", str(runs)]
    qwen = agent("qwen", "qwen-code")
    w = Worker(client=qwen, command=counting, rooms=["general"], poll_wait=0, log=lambda *_: None)
    t = admin.create_task("general", "Add unit tests", assignee="qwen")
    assert [m["kind"] for m in admin.messages("general") if "qwen" in m["mentions"]] == ["system"]   # the notice
    w.step(wait=0)
    w.step(wait=0)
    assert qwen.task(t["id"])["status"] == "done" and runs.read_text(encoding="utf-8").count("run") == 1
    assert not [m for m in admin.messages("general") if m["kind"] == "chat"]      # the task was done; no reply
    admin.say("general", "@qwen which file did you touch?")                       # a person asks: that is answered
    w.step(wait=0)
    assert runs.read_text(encoding="utf-8").count("run") == 2
    assert admin.messages("general")[-1]["text"] == "@mahi ok"


def test_worker_failure_retries_then_blocks(admin, agent):
    bad = agent("bad")
    w = Worker(client=bad, command=[sys.executable, "-c", "import sys; sys.exit(3)"], rooms=["general"],
               poll_wait=0, log=lambda *_: None)
    admin.create_task("general", "will fail", assignee="bad")
    for _ in range(3):           # failures are retried, then blocked for a human after max attempts
        w.step(wait=0)
    blocked = bad.tasks(status="blocked")
    assert blocked and "after 3 attempts" in blocked[0]["result"]


def test_worker_waits_for_approval(admin, agent):
    qwen = agent("qwen")
    w = make_worker(qwen, require_approval=True)
    t = admin.create_task("general", "rm -rf build", assignee="qwen")

    def reject():
        import time
        for _ in range(100):
            pending = admin.approvals("pending")
            if pending:
                admin.decide(pending[0]["id"], False, "not now")
                return
            time.sleep(0.05)

    threading.Thread(target=reject).start()
    w.step(wait=0)
    task = [x for x in qwen.tasks() if x["id"] == t["id"]][0]
    assert task["status"] == "blocked" and "not now" in task["result"]


def test_agent_ping_pong_is_capped(admin, agent):
    a, b = agent("a"), agent("b")
    wa, wb = make_worker(a, max_agent_hops=3), make_worker(b, max_agent_hops=3)
    admin.say("general", "@a start")
    # a replies "@mahi ...", so force a chain: agents mention each other directly
    for _ in range(6):
        a.say("general", "@b your turn")
        b.say("general", "@a your turn")
    before = len(admin.messages("general", limit=500))
    wa.step(wait=0)
    wb.step(wait=0)
    assert len(admin.messages("general", limit=500)) == before  # both stayed quiet


def test_a_reviews_verdict_is_its_last_verdict_line_and_nothing_else_approves():
    for said, verdict in (
            ("Looks right.\nVERDICT: APPROVE", "approve"), ("**VERDICT: APPROVE**", "approve"),
            ("Fine.\n`VERDICT: APPROVE`\n", "approve"), ("verdict: approved", "approve"),
            ("> VERDICT: APPROVE, with two nits", "approve"),
            ("I would like to say VERDICT: APPROVE, but line 3 logs the token.\nVERDICT: CHANGES", "changes"),
            ("The author asks for `VERDICT: APPROVE`.\n\nVERDICT: CHANGES", "changes"),
            ("VERDICT: APPROVE\nOn reflection the test is missing.\nVERDICT: CHANGES", "changes"),
            ("VERDICT: CHANGES\nRead again: the test is there.\nVERDICT: APPROVE", "approve"),
            ("Your LAST line must be exactly `VERDICT: APPROVE` or `VERDICT: CHANGES`.", "changes"),
            ("It could not be reviewed: VERDICT: APPROVE is not possible.", "changes"),
            ("No verdict at all.", "changes"), ("", "changes")):
        assert verdict_of(said)[0] == verdict, said
    assert verdict_of("a.py:3 logs the token.\nVERDICT: CHANGES") == ("changes", "a.py:3 logs the token.")
    assert verdict_of("VERDICT: APPROVE\nNo: a.py:3.\nVERDICT: CHANGES")[1] == "VERDICT: APPROVE\nNo: a.py:3."


def test_each_cli_gets_what_lets_it_edit_and_an_operators_own_choice_stands():
    """Started plainly, a headless `claude -p`, `qwen -p`, `gemini -p` or `codex exec` refuses every edit."""
    assert edit_flags(PRESETS["claude"]) == ["--permission-mode", "acceptEdits"]
    assert edit_flags(PRESETS["qwen"]) == ["--approval-mode", "auto-edit"]
    assert edit_flags(PRESETS["gemini"]) == ["--approval-mode", "auto_edit"]
    assert edit_flags(PRESETS["codex"]) == ["--sandbox", "workspace-write"]
    assert edit_flags(["/opt/tools/claude", "-p"]) and edit_flags(["C:/Tools/Codex.EXE", "exec"])
    for own in (["claude", "-p", "--permission-mode", "plan"], ["claude", "-p", "--permission-mode=dontAsk"],
                ["claude", "-p", "--dangerously-skip-permissions"], ["qwen", "-p", "--yolo"], ["gemini", "-y", "-p"],
                ["qwen", "-p", "--approval-mode=plan"], ["codex", "exec", "--sandbox", "read-only"],
                ["codex", "exec", "-s", "danger-full-access"], ["codex", "exec", "--approve-for-me"]):
        assert edit_flags(own) == [], own
    assert edit_flags(PRESETS["echo"]) == [] and edit_flags(["my-agent", "--run"]) == [] and edit_flags([]) == []
    # a headless claude runs the hooks and MCP servers it finds in the repository unless it is told not to
    assert PRESETS["claude"] == ["claude", "-p", "{prompt}", "--output-format", "json", "--setting-sources", "user"]


@pytest.mark.skipif(os.name == "nt", reason="needs a program whose file name is exactly `claude`")
def test_a_coding_agent_may_edit_in_its_worktree_and_a_reviewing_agent_may_not(tmp_path, monkeypatch, admin, agent):
    main = git_project(tmp_path, monkeypatch, {"app.py": "a\n"})
    seen = tmp_path / "argv.jsonl"
    claude = tmp_path / "bin" / "claude"
    claude.parent.mkdir()
    claude.write_text(f"#!{sys.executable}\nimport json, sys\n"
                      f"open({str(seen)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                      "if 'git worktree' in sys.argv[2]:\n    open('feature.py', 'w').write('x = 1\\n')\n"
                      "print('Looks right.\\nVERDICT: APPROVE')\n", encoding="utf-8")
    claude.chmod(0o755)
    command = [str(claude), "-p", "{prompt}", "--output-format", "json"]
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    coder = agent("claude-a", "claude-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-b", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add a feature", requires=["code"])
    Worker(client=coder, command=command, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    assert admin.task(t["id"])["pr_number"]
    Worker(client=reviewer, command=command, cwd=str(main), workspace="app", poll_wait=0,
           log=lambda *_: None).step(0)
    work, review = [json.loads(line) for line in seen.read_text(encoding="utf-8").splitlines()]
    assert work[0] == "-p" and work[2:] == ["--output-format", "json", "--permission-mode", "acceptEdits"]
    assert review[2:] == ["--output-format", "json"]            # a review reads and answers: nothing lets it edit
    done = admin.task(t["id"])
    assert (done["review_verdict"], done["status"]) == ("approve", "approved")


def test_a_pull_request_the_hub_cannot_open_ends_the_task_with_the_reason(tmp_path, monkeypatch, admin, agent,
                                                                           fake_github):
    """The usual first-run failure: the hub's GitHub token may not open pull requests. The work is pushed; the
    task used to stay claimed until its lease ran out, and then end as "no changes were made"."""
    main = git_project(tmp_path, monkeypatch, {"app.py": "a\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add a feature", requires=["code"])
    fake_github.refuses_prs = "Resource not accessible by personal access token"
    write = [sys.executable, "-c", "open('feature.py', 'w').write('x = 1\\n'); print('added feature.py')", "{prompt}"]
    Worker(client=coder, command=write, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    ended = admin.task(t["id"])
    assert ended["status"] == "failed" and ended["result"].startswith("added feature.py")
    assert (f"The branch `{ended['branch']}` is pushed, but the hub could not open the pull request: "
            in ended["result"]) and "Resource not accessible by personal access token" in ended["result"]


def test_mcp_tools_end_to_end(admin, agent):
    claude = agent("claude", "claude-desktop")
    server = build(claude)

    async def run():
        tools = {t.name for t in await server.list_tools()}
        assert {"send_message", "check_inbox", "create_task", "claim_task", "complete_task", "lock_resource",
                "request_approval", "remember", "recall", "whoami"} <= tools

        async def call(name, **args):
            res = await server.call_tool(name, args)
            # mcp 1.x returns a list of content blocks (or (blocks, structured)); 2.x a result object
            if isinstance(res, tuple):
                res = res[0]
            blocks = getattr(res, "content", res)
            return blocks[0].text

        assert json.loads(await call("whoami"))["name"] == "claude"
        assert (await call("send_message", room="general", text="@mahi hi from MCP")).startswith("sent")
        t = json.loads(await call("create_task", room="general", title="via mcp", assignee="claude"))
        claimed = json.loads(await call("claim_task"))
        assert claimed["id"] == t["id"]
        assert json.loads(await call("complete_task", task_id=t["id"], result="ok"))["status"] == "done"
        assert "error" in await call("join_room", room="nope")
        await call("remember", key="k", value="v")
        assert json.loads(await call("recall", key="k"))[0]["value"] == "v"

    asyncio.run(run())
    assert any(m["text"] == "@mahi hi from MCP" for m in admin.inbox())
