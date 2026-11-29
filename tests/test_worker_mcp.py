import asyncio
import json
import sys
import threading

from agentcollab.mcp_server import build
from agentcollab.worker import PRESETS, Worker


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
