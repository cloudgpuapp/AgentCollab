import threading
import time

import httpx
import pytest

from agentcollab.sdk import HubError


def test_auth_required(hub):
    assert httpx.get(f"{hub}/api/rooms").status_code == 401
    assert httpx.get(f"{hub}/api/rooms", headers={"X-Agent-Token": "nope"}).status_code == 401
    assert httpx.get(f"{hub}/healthz").json()["ok"] is True
    assert "AgentCollab" in httpx.get(hub).text


def test_only_humans_register_and_approve(admin, agent):
    claude = agent("claude", "claude-code")
    with pytest.raises(HubError, match="403"):
        claude.register("evil")
    a = claude.request_approval("general", "git push --force")
    with pytest.raises(HubError, match="403"):
        claude.decide(a["id"], True)
    assert admin.decide(a["id"], True, "ok")["status"] == "approved"
    with pytest.raises(HubError, match="409"):
        admin.decide(a["id"], False)


def test_duplicate_and_bad_names(admin):
    admin.register("qwen")
    with pytest.raises(HubError, match="409"):
        admin.register("qwen")
    with pytest.raises(HubError, match="invalid"):
        admin.register("bad name!")


def test_rooms_messages_and_mentions(admin, agent):
    claude, qwen = agent("claude"), agent("qwen")
    claude.create_room("dev", "backend work")
    qwen.join("dev")
    claude.say("dev", "@qwen please write the parser")
    claude.say("dev", "note to self")
    admin.say("general", "@here standup in 5")  # qwen isn't in general

    inbox = qwen.inbox()
    assert [m["text"] for m in inbox] == ["@qwen please write the parser"]
    assert inbox[0]["mentions"] == ["qwen"]
    assert claude.inbox() == []  # own messages never appear in own inbox

    qwen.join("general")
    assert any("standup" in m["text"] for m in qwen.inbox())
    msgs = claude.messages("dev")
    assert [m["sender"] for m in msgs] == ["claude", "claude"]
    assert claude.messages("dev", after=msgs[0]["id"])[0]["text"] == "note to self"


def test_inbox_long_poll_wakes_up(admin, agent):
    qwen = agent("qwen")
    qwen.join("general")
    threading.Timer(0.3, lambda: admin.say("general", "@qwen ping")).start()
    t0 = time.monotonic()
    got = qwen.inbox(wait=10)
    assert got and got[0]["text"] == "@qwen ping"
    assert time.monotonic() - t0 < 5


def test_task_lifecycle_with_dependencies(admin, agent):
    claude, qwen = agent("claude"), agent("qwen")
    for c in (claude, qwen):
        c.join("general")
    design = admin.create_task("general", "Design API", assignee="claude")
    build = admin.create_task("general", "Build API", assignee="qwen", depends_on=[design["id"]])
    anyone = admin.create_task("general", "Write docs")

    # qwen can't start the build before design is done, so it gets the 'any' task
    assert qwen.claim()["id"] == anyone["id"]
    assert claude.claim()["id"] == design["id"]  # assigned-to-me wins over 'any'
    assert qwen.claim() is None
    with pytest.raises(HubError, match="403"):
        qwen.complete(design["id"], "stolen")
    claude.complete(design["id"], "OpenAPI spec in docs/api.yaml")
    t = qwen.claim()
    assert t["id"] == build["id"] and t["status"] == "claimed"
    qwen.complete(build["id"], "boom", status="failed")
    assert qwen.tasks(status="failed")[0]["id"] == build["id"]

    texts = [m["text"] for m in admin.messages("general")]
    assert any(f"Task #{build['id']} for @qwen" in x for x in texts)
    assert any(x.startswith(f"✅ Task #{design['id']} done @mahi") for x in texts)
    # completion notifies the task creator
    assert any("Design API" in m["text"] for m in admin.inbox())


def test_claim_is_atomic(admin, agent):
    workers = [agent(f"w{i}") for i in range(6)]
    for w in workers:
        w.join("general")
    admin.create_task("general", "only one")
    results = []
    threads = [threading.Thread(target=lambda w=w: results.append(w.claim())) for w in workers]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(1 for r in results if r) == 1


def test_locks(admin, agent):
    claude, qwen = agent("claude"), agent("qwen")
    claude.lock("src/parser.py")
    with pytest.raises(HubError, match="locked by claude"):
        qwen.lock("src/parser.py")
    with pytest.raises(HubError, match="403"):
        qwen.unlock("src/parser.py")
    claude.lock("src/parser.py")  # re-entrant for the holder
    claude.unlock("src/parser.py")
    qwen.lock("src/parser.py", ttl=0.2)
    time.sleep(0.3)
    claude.lock("src/parser.py")  # expired lock can be taken
    assert admin.unlock("src/parser.py")["released"] is True  # human can force-release


def test_approval_wait(admin, agent):
    claude = agent("claude")
    a = claude.request_approval("general", "deploy to prod", "v1.2")
    threading.Timer(0.3, lambda: admin.decide(a["id"], False, "freeze week")).start()
    res = claude.wait_for_approval(a["id"], timeout=10)
    assert res["status"] == "rejected" and res["reason"] == "freeze week"


def test_memory_is_private_per_agent(agent):
    claude, qwen = agent("claude"), agent("qwen")
    claude.remember("plan", "do X then Y")
    assert claude.recall("plan")[0]["value"] == "do X then Y"
    assert qwen.recall() == []


def test_audit_and_presence(admin, agent):
    claude = agent("claude", "claude-code")
    claude.set_status("busy")
    me = {a["name"]: a for a in admin.agents()}
    assert me["claude"]["status"] == "busy" and me["claude"]["runtime"] == "claude-code"
    assert "token" not in me["claude"]
    actions = [a["action"] for a in admin.audit()]
    assert "agent.register" in actions


def test_websocket_events(hub, admin):
    from websockets.sync.client import connect

    ws_url = hub.replace("http", "ws") + "/ws?token=ac_admin_test"
    with connect(ws_url) as ws:
        admin.say("general", "hello")
        seen = []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            import json
            ev = json.loads(ws.recv(timeout=5))
            seen.append(ev["type"])
            if ev["type"] == "message":
                assert ev["data"]["text"] == "hello"
                break
        assert "message" in seen


def test_tasks_travel_without_their_diff(admin, agent):
    """One agent's uncommitted changes (up to 300 KB) used to ride along in every task list, event and tool answer."""
    import asyncio
    import json

    from agentcollab.mcp_server import build
    dev = agent("qwen", "qwen-code", ["code"])
    t = admin.create_task("general", "big change")
    quiet = admin.create_task("general", "untouched")
    dev.claim(task_id=t["id"])
    big = "diff --git a/a.py b/a.py\n" + "+x = 1\n" * 40000
    after = dev.heartbeat(t["id"], diff=big)
    assert "live_diff" not in after and after["has_live_diff"] is True
    listed = {row["id"]: row for row in admin.tasks()}
    assert all("live_diff" not in row for row in listed.values())
    assert (listed[t["id"]]["has_live_diff"], listed[quiet["id"]]["has_live_diff"]) == (True, False)
    assert len(json.dumps(admin.tasks())) < 6000 and len(json.dumps(admin.task(t["id"]))) < 3000
    assert admin.diff(t["id"], source="live")["diff"] == big          # one call away for whoever wants to read it
    assert admin.diff(quiet["id"])["diff"] == ""
    assert [c["has_live_diff"] for c in admin.changes()["tasks"]] == [True]

    async def tool():
        res = await build(dev).call_tool("list_tasks", {})
        res = res[0] if isinstance(res, tuple) else res
        return getattr(res, "content", res)[0].text
    assert len(asyncio.run(tool())) < 6000                            # what an agent's model is handed
